"""The turn loop.

One rule governs the shape of this file: **the conversation is append-only and
we resend it verbatim**. Reasoning items go back exactly as they arrived
(encrypted content included), tool outputs go back clipped once and never
re-clipped, and nothing is rewritten between turns. That is what makes the
prompt cache hit, and the cache is where the token savings actually live.
"""

from __future__ import annotations

import json
import queue
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from .context_files import FileMentionError, prepare_mentions
from .goals import Goal, GoalStore
from .ledger import Ledger
from .media import ImageAttachment
from .model import Event, ModelClient
from .prompt import SYSTEM_PROMPT
from .project_docs import (
    DEFAULT_MAX_BYTES,
    ProjectInstructions,
    ScopedProjectDocs,
    compose,
    load as load_project_docs,
)
from .session import Session, prune_to_latest_compaction
from .tools.base import Registry, ToolContext, ToolResult
from .tools.goal import GoalTool


@dataclass
class Step:
    """What the caller sees while a turn runs."""

    kind: str  # reasoning | text | tool_call | tool_result | status | compaction | autonomous | goal | steering | usage | error
    text: str = ""
    name: str = ""
    meta: dict = field(default_factory=dict)


@dataclass
class Agent:
    registry: Registry
    client: ModelClient = field(default_factory=ModelClient)
    cwd: Path = field(default_factory=Path.cwd)
    ledger: Ledger = field(default_factory=Ledger)
    session: Session | None = None
    instructions: str | None = None
    project_doc_max_bytes: int = DEFAULT_MAX_BYTES
    post_edit: str = "fix"
    include_user_instructions: bool = True
    project_instructions: ProjectInstructions = field(
        init=False, default_factory=ProjectInstructions
    )
    max_steps: int = 200
    approve: Callable[[str, dict], bool] | None = None
    items: list[dict] = field(default_factory=list)
    steering: queue.Queue[str] = field(
        default_factory=lambda: queue.Queue(maxsize=32), repr=False
    )
    goal_store: GoalStore | None = None

    def __post_init__(self) -> None:
        if self.instructions is None:
            self.project_instructions = load_project_docs(
                self.cwd,
                self.project_doc_max_bytes,
                include_user=self.include_user_instructions,
            )
            self.instructions = compose(SYSTEM_PROMPT, self.project_instructions)
        nested_budget = max(
            0, self.project_doc_max_bytes - self.project_instructions.bytes_read
        )
        self.ctx = ToolContext(
            cwd=self.cwd,
            ledger=self.ledger,
            approve=self.approve,
            state={
                "scoped-project-docs": ScopedProjectDocs(
                    self.cwd, max_bytes=nested_budget
                ),
                "post_edit": self.post_edit,
            },
        )
        self.ctx.state["model-client"] = self.client
        if self.goal_store is not None:
            self.bind_goal_store(self.goal_store)
        if self.session and not self.client.cache_key:
            self.client.cache_key = f"mjj-{self.session.id}"

    def bind_goal_store(self, store: GoalStore) -> None:
        """Bind durable goal state and keep its tool schema in the stable prefix."""
        self.goal_store = store
        self.ctx.state["goal-store"] = store
        # Always expose the tool while a store is bound so enabling a goal
        # mid-session does not reshuffle tool schemas and bust the prompt cache.
        self.registry.add(GoalTool())

    def current_goal(self) -> Goal | None:
        return self.goal_store.load() if self.goal_store is not None else None

    # -- conversation -------------------------------------------------------

    def user(self, text: str, images: tuple[ImageAttachment, ...] = ()) -> None:
        if images:
            manifest = "\n".join(
                f'- path="{image.path}" width={image.width} height={image.height} '
                f'webp_bytes={image.encoded_bytes}'
                for image in images
            )
            text += (
                "\n\n<attached_images>\n"
                + manifest
                + "\n</attached_images>\n"
                "The images above are also available to vision. Their source paths "
                "may be read or copied with tools when the task needs the bytes."
            )
        content = [{"type": "input_text", "text": text}]
        content.extend(image.response_part() for image in images)
        self.append(
            {
                "type": "message",
                "role": "user",
                "content": content,
            }
        )

    def append(self, item: dict) -> None:
        self.items.append(item)
        if self.session:
            self.session.record(item)

    def steer(self, text: str) -> bool:
        """Queue user guidance for the next safe model boundary."""
        if not text.strip():
            return False
        try:
            self.steering.put_nowait(text.strip())
        except queue.Full:
            return False
        return True

    def _drain_steering(self) -> list[str]:
        drained = []
        while True:
            try:
                text = self.steering.get_nowait()
            except queue.Empty:
                break
            self.user(text)
            drained.append(text)
        return drained

    # -- the loop -----------------------------------------------------------

    def run(
        self,
        prompt: str | None = None,
        images: tuple[ImageAttachment, ...] = (),
        *,
        auto_next_steps: bool = False,
        auto_next_idea: bool = False,
        max_autonomous_turns: int = 0,
    ) -> Iterator[Step]:
        goal = self.current_goal()
        if goal is not None and goal.status == "active":
            self.registry.add(GoalTool())
            prompt = _goal_contract(goal, prompt)
        if prompt or images:
            try:
                mentions = prepare_mentions(prompt or "", self.cwd)
            except FileMentionError as exc:
                yield Step(kind="error", text=f"file attachment: {exc}")
                return
            combined_images = _dedupe_images((*images, *mentions.images))
            text = mentions.text or "Describe and inspect the attached image."
            self.user(text, combined_images)
        autonomous_turns = 0
        tool_rounds = 0
        while tool_rounds < self.max_steps:
            for steering in self._drain_steering():
                yield Step(kind="steering", text=steering)
            calls: list[dict] = []
            response_start = len(self.items)
            emitted_text = False
            emitted_reasoning = False
            started = time.monotonic()
            try:
                for event in self.client.stream(
                    self.items,
                    self.instructions,
                    self.registry.schemas(),
                ):
                    step = self._consume(
                        event,
                        calls,
                        reasoning_seen=emitted_reasoning,
                    )
                    if step is not None:
                        emitted_text = emitted_text or step.kind == "text"
                        emitted_reasoning = emitted_reasoning or step.kind == "reasoning"
                        yield step
            except Exception as exc:
                yield Step(kind="error", text=f"{type(exc).__name__}: {exc}")
                return
            yield Step(
                kind="usage",
                text=self.client.usage.summary(
                    max_output_tokens=self.client.max_output_tokens
                ),
                meta={
                    "seconds": round(time.monotonic() - started, 2),
                    "usage": asdict(self.client.usage),
                    "max_output_tokens": self.client.max_output_tokens,
                },
            )
            if not calls:
                if not emitted_text:
                    final_text = _latest_assistant_text(self.items[response_start:])
                    if final_text:
                        yield Step(kind="text", text=final_text)
                    else:
                        yield Step(
                            kind="error",
                            text="model completed without an assistant message",
                        )
                        return
                steered = self._drain_steering()
                if steered:
                    for steering in steered:
                        yield Step(kind="steering", text=steering)
                    tool_rounds = 0
                    continue
                goal = self.current_goal()
                if goal is not None and goal.status == "active":
                    under_limit = (
                        max_autonomous_turns == 0
                        or autonomous_turns < max_autonomous_turns
                    )
                    if under_limit:
                        autonomous_turns += 1
                        follow_up = _goal_continuation(goal) + _plan_continuation(
                            self.ctx.state
                        )
                        self.user(follow_up)
                        yield Step(
                            kind="goal",
                            text=follow_up,
                            meta={
                                "id": goal.id,
                                "status": goal.status,
                                "turn": autonomous_turns,
                            },
                        )
                        tool_rounds = 0
                        continue
                    yield Step(
                        kind="goal",
                        text="goal remains active; continuation budget reached",
                        meta={
                            "id": goal.id,
                            "status": "checkpoint",
                            "turn": autonomous_turns,
                        },
                    )
                    return
                if goal is not None and goal.status in ("complete", "blocked"):
                    yield Step(
                        kind="goal",
                        text=goal.summary(),
                        meta={"id": goal.id, "status": goal.status},
                    )
                    return
                autonomous = auto_next_steps or auto_next_idea
                under_limit = (
                    max_autonomous_turns == 0
                    or autonomous_turns < max_autonomous_turns
                )
                if autonomous and under_limit:
                    autonomous_turns += 1
                    follow_up = _autonomous_prompt(
                        auto_next_steps, auto_next_idea, turn=autonomous_turns
                    )
                    self.user(follow_up)
                    yield Step(
                        kind="autonomous",
                        text=follow_up,
                        meta={"turn": autonomous_turns},
                    )
                    tool_rounds = 0
                    continue
                return
            for call in calls:
                yield from self._invoke(call)
            tool_rounds += 1
        yield Step(kind="error", text=f"agent exceeded {self.max_steps} tool rounds")

    def _consume(
        self,
        event: Event,
        calls: list[dict],
        *,
        reasoning_seen: bool = False,
    ) -> Step | None:
        kind = event.type
        if kind in {
            "mjj.retry",
            "mjj.request_fallback",
            "mjj.effort_adjusted",
            "mjj.provider_fallback",
        }:
            return Step(
                kind="status",
                text=event.data.get("message", ""),
                meta=event.data,
            )
        if kind == "response.reasoning_summary_text.delta":
            return Step(kind="reasoning", text=event.delta)
        if kind == "response.output_text.delta":
            return Step(kind="text", text=event.delta)
        if kind != "response.output_item.done":
            return None
        item = event.item
        item_type = item.get("type")
        if item_type == "compaction":
            self.append(item)
            self.items, dropped = prune_to_latest_compaction(self.items)
            if self.session:
                self.session.note(compaction=True, dropped_items=dropped)
            return Step(kind="compaction", meta={"dropped_items": dropped})
        if item_type == "reasoning":
            # Verbatim, including encrypted_content. Rewriting or dropping this
            # makes the model re-think work it already did.
            self.append(item)
            # Most Responses streams expose summary deltas before this final
            # item. Compatibility/non-streaming responses often expose only
            # the completed item, so recover its displayable summary here.
            if reasoning_seen:
                return None
            text = _reasoning_text(item)
            return Step(kind="reasoning", text=text) if text else None
        if item_type == "message":
            self.append(item)
            return None
        if item_type == "function_call":
            self.append(item)
            calls.append(item)
            meta = {}
            if item.get("name") == "shell":
                command = _job_command(self.ctx.state, item.get("arguments", "") or "{}")
                if command:
                    meta["command"] = command
            return Step(
                kind="tool_call",
                name=item.get("name", ""),
                text=item.get("arguments", ""),
                meta=meta,
            )
        # Anything else (web_search_call, custom tool types) is still part of
        # the transcript the model expects to see next turn.
        self.append(item)
        return None

    def _invoke(self, call: dict) -> Iterator[Step]:
        name = call.get("name", "")
        result: ToolResult = self.registry.dispatch(
            name, call.get("arguments", "") or "{}", self.ctx
        )
        output = {
            "type": "function_call_output",
            "call_id": call.get("call_id", ""),
            "output": result.output,
        }
        if call.get("caller"):
            output["caller"] = call["caller"]
        self.append(output)
        yield Step(
            kind="tool_result",
            name=name,
            text=result.output,
            meta={"ok": result.ok, **result.meta},
        )
        pending = self.ctx.state.pop("pending_vision", None)
        if pending:
            attachments = []
            notes = []
            for entry in pending:
                attachment = entry.get("attachment")
                if attachment is None:
                    continue
                attachments.append(attachment)
                relative = entry.get("relative") or attachment.path.name
                note = entry.get("note") or ""
                notes.append(
                    f"- {relative}" + (f" · {note}" if note else "")
                )
            if attachments:
                prompt = (
                    "Vision follow-up from read_image. Inspect the attached "
                    "image(s) and continue the task with concrete visual feedback.\n"
                    + "\n".join(notes)
                )
                self.user(prompt, tuple(attachments))


def render(steps: Iterator[Step], out, verbose: bool = False) -> int:
    """Plain-text rendering for ``mjj exec``. Returns a process exit code."""
    failed = False
    for step in steps:
        if step.kind == "text":
            out.write(step.text)
        elif step.kind == "reasoning":
            out.write(step.text)
        elif step.kind == "tool_call":
            label = tool_progress(step, verbose=verbose)
            out.write(f"\n· {label}\n")
        elif step.kind == "tool_result":
            body = step.text if verbose else _first_lines(step.text, 3)
            marker = "" if step.meta.get("ok", True) else " (failed)"
            out.write(f"{body}{marker}\n")
        elif step.kind == "usage" and verbose:
            out.write(f"\n[{step.text}]\n")
        elif step.kind == "compaction" and verbose:
            out.write(f"\n[compacted {step.meta.get('dropped_items', 0)} items]\n")
        elif step.kind == "autonomous":
            out.write(f"\n↻ autonomous continuation {step.meta.get('turn', 0)}\n")
        elif step.kind == "goal":
            out.write(
                f"\n◎ goal {step.meta.get('status', 'active')}"
                f" · turn {step.meta.get('turn', 0)}\n"
            )
        elif step.kind == "steering":
            out.write("\n↪ steering queued\n")
        elif step.kind == "error":
            failed = True
            out.write(f"\nerror: {step.text}\n")
        out.flush()
    out.write("\n")
    return 1 if failed else 0


def render_exec(
    steps: Iterator[Step], out, err, *, verbose: bool = False, jsonl: bool = False
) -> tuple[int, str]:
    """Render a headless run with final text isolated from progress output."""
    failed = False
    response_text: list[str] = []
    response_called_tool = False
    final_text = ""
    for step in steps:
        if jsonl:
            event = {"type": step.kind}
            if step.name:
                event["name"] = step.name
            if step.text:
                event["text"] = step.text
            if step.meta:
                event["meta"] = step.meta
            out.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
            out.flush()
        if step.kind == "text":
            response_text.append(step.text)
        elif step.kind == "reasoning" and not jsonl:
            err.write(step.text)
            err.flush()
        elif step.kind == "tool_call":
            response_called_tool = True
            if not jsonl:
                err.write(f"· {tool_progress(step, verbose=verbose)}\n")
                err.flush()
        elif step.kind == "tool_result" and not jsonl:
            body = step.text if verbose else _first_lines(step.text, 3)
            marker = "" if step.meta.get("ok", True) else " (failed)"
            err.write(f"{body}{marker}\n")
            err.flush()
        elif step.kind == "usage":
            if not response_called_tool:
                final_text = "".join(response_text)
            if verbose and not jsonl:
                err.write(f"[{step.text}]\n")
                err.flush()
            response_text.clear()
            response_called_tool = False
        elif step.kind == "compaction" and verbose and not jsonl:
            err.write(f"[compacted {step.meta.get('dropped_items', 0)} items]\n")
            err.flush()
        elif step.kind == "autonomous" and not jsonl:
            err.write(f"↻ autonomous continuation {step.meta.get('turn', 0)}\n")
            err.flush()
        elif step.kind == "goal" and not jsonl:
            err.write(
                f"◎ goal {step.meta.get('status', 'active')}"
                f" · turn {step.meta.get('turn', 0)}\n"
            )
            err.flush()
        elif step.kind == "steering" and not jsonl:
            err.write("↪ steering applied\n")
            err.flush()
        elif step.kind == "error":
            failed = True
            if not jsonl:
                err.write(f"error: {step.text}\n")
                err.flush()
    if response_text and not response_called_tool:
        final_text = "".join(response_text)
    if not jsonl and final_text:
        out.write(final_text)
        if not final_text.endswith("\n"):
            out.write("\n")
        out.flush()
    return (1 if failed else 0), final_text


_PATCH_FILE = re.compile(r"\*\*\* (Add|Update|Delete) File: (.+)$", re.MULTILINE)


def _job_command(state: object, arguments: str) -> str:
    """Command preview for a queued shell job, for poll-step labels."""
    try:
        args = json.loads(arguments)
    except ValueError:
        return ""
    if not isinstance(args, dict) or not args.get("job"):
        return ""
    jobs = state.get("shell-jobs") if isinstance(state, dict) else None
    entry = jobs.get(str(args["job"])) if isinstance(jobs, dict) else None
    command = getattr(entry, "command", "")
    return str(command)[:160] if command else ""


def _patch_label(patch: object) -> str:
    """Name patched files so an edit line says what changed, not just 'editing'."""
    if not isinstance(patch, str):
        return "editing files"
    verbs: dict[str, list[str]] = {}
    for match in _PATCH_FILE.finditer(patch):
        verbs.setdefault(match.group(1).lower(), []).append(match.group(2).strip())
    if not verbs:
        return "editing files"
    parts = []
    for verb in ("add", "update", "delete"):
        paths = verbs.get(verb)
        if not paths:
            continue
        names = ", ".join(paths[:2])
        if len(paths) > 2:
            names += f" +{len(paths) - 2} more"
        parts.append(f"{verb} {names}")
    label = " · ".join(parts)
    return label[:110] + "…" if len(label) > 110 else label


def _first_lines(text: str, count: int) -> str:
    lines = text.splitlines()
    if len(lines) <= count:
        return text
    return "\n".join(lines[:count]) + f"\n  … {len(lines) - count} more lines"


def tool_progress(step: Step, *, verbose: bool = False) -> str:
    """Turn wire-level tool JSON into progress a human can scan."""
    try:
        args = json.loads(step.text or "{}")
    except ValueError:
        args = {}
    if step.name == "skill":
        return (
            f"workflow {args['name']}"
            if args.get("name")
            else "workflows"
        )
    if step.name == "goal":
        return f"updating goal: {args.get('action', 'status')}"
    if step.name == "update_plan":
        return "updating the task plan"
    if step.name == "delegate":
        tasks = args.get("tasks")
        count = len(tasks) if isinstance(tasks, list) else 0
        return f"delegating {count} bounded task{'' if count == 1 else 's'}"
    if step.name.startswith("mcp__"):
        return f"calling {step.name}"
    if step.name == "apply_patch":
        return _patch_label(args.get("input"))
    if step.name == "checkpoint":
        return (
            f"restoring checkpoint {args.get('id', 'latest')}"
            if args.get("action") == "undo"
            else "listing checkpoints"
        )
    if step.name == "shell":
        if args.get("job"):
            command = str(step.meta.get("command") or "").strip()
            return (
                f"await {args['job']}: {command}"
                if command
                else f"await shell job {args['job']}"
            )
        command = args.get("command", "")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        return str(command)[:120]
    if step.name == "read":
        path = str(args.get("path") or "")
        start, end = args.get("start"), args.get("end")
        if isinstance(start, int) and isinstance(end, int):
            return f"reading {path} · lines {start}-{end}"
        return f"reading {path}".rstrip()
    if step.name == "list":
        return f"list {args.get('path') or '.'}"
    if step.name == "search":
        query = str(args.get("query", "")).strip()
        if len(query) > 80:
            query = query[:79] + "…"
        scope = args.get("path")
        return f"search {query}".rstrip() + (f" · in {scope}" if scope else "")
    if step.name == "navigate":
        return f"{args.get('action', 'navigating')} {args.get('path', '')}".rstrip()
    if step.name == "check":
        if args.get("job"):
            return f"polling check job {args['job']}"
        return "formatting and checking" if args.get("format") else "checking files"
    if step.name == "display_image":
        return f"displaying {args.get('path', '')}".rstrip()
    rendered = step.text if verbose else step.text[:120]
    suffix = "…" if len(step.text) > len(rendered) else ""
    return f"{step.name} {rendered}{suffix}".rstrip()


def _latest_assistant_text(items: list[dict]) -> str:
    for item in reversed(items):
        if item.get("type") != "message" or item.get("role") != "assistant":
            continue
        return "".join(
            part.get("text", "")
            for part in item.get("content", [])
            if part.get("type") in ("output_text", "text")
        )
    return ""


def _reasoning_text(item: dict) -> str:
    """Return readable reasoning summary text from a completed model item.

    The encrypted payload is intentionally ignored for display and retained in
    the transcript by ``_consume``. Providers disagree on whether summaries
    are strings or typed ``summary_text`` blocks, so accept both wire shapes.
    """
    summary = item.get("summary")
    if isinstance(summary, str):
        return summary
    if isinstance(summary, list):
        parts: list[str] = []
        for block in summary:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("summary_text")
                if isinstance(text, str):
                    parts.append(text)
        if parts:
            return "".join(parts)
    fallback = item.get("reasoning_content") or item.get("reasoning")
    return fallback if isinstance(fallback, str) else ""


def _dedupe_images(images: tuple[ImageAttachment, ...]) -> tuple[ImageAttachment, ...]:
    unique: list[ImageAttachment] = []
    seen: set[Path] = set()
    for image in images:
        if image.path in seen:
            continue
        seen.add(image.path)
        unique.append(image)
    return tuple(unique)


_AUTO_NEXT_REVIEW_INTERVAL = 3

_AUTO_NEXT_STEPS_TEMPLATES: tuple[str, ...] = (
    "Continue with the most valuable next implementation step toward the current "
    "objective, then run focused verification before stopping.",
    "Inspect the current workspace state, fix the next concrete issue or gap, "
    "and verify the result with targeted checks.",
    "Carry the work forward pragmatically: implement the next concrete change, "
    "test it (using `py`/Mojo env when benchmarking or validating logic), and check for regressions.",
    "Audit edge cases, error handling, and test coverage on the changes so far, "
    "and close the most important remaining gap.",
)

_AUTO_NEXT_IDEA_TEMPLATES: tuple[str, ...] = (
    "Search the codebase for TODOs, architectural gaps, or reliability issues. "
    "Compile a prioritized list of at least three concrete next ideas ranked by impact vs. effort, "
    "then immediately select and begin implementing the #1 highest-impact idea with focused verification.",
    "Inspect performance bottlenecks, hot paths, or compute-heavy code (you can benchmark in Python/Mojo "
    "via `py` in our Mojo env). Produce a prioritized next-ideas list ranked by measurable speedup, "
    "then automatically start implementing and verifying the top idea.",
    "Audit test coverage, edge cases, and failure modes across recently touched modules. "
    "Build a prioritized list of high-value improvements, then pick the top-ranked item "
    "and start implementing it right away.",
    "Evaluate developer experience, CLI/TUI ergonomics, and clarity of outputs/errors. "
    "Draft a prioritized next-ideas list ranked by user impact, then immediately begin "
    "implementing and testing the highest-impact improvement.",
)

_AUTO_NEXT_STEPS_REVIEW_TEMPLATE = (
    "Review: Step back and assess your recent reasoning, tool trace, and the original "
    "objective. Confirm whether you are on track, run any missing verification, and "
    "take the highest-value next concrete step."
)

_AUTO_NEXT_IDEA_REVIEW_TEMPLATE = (
    "Review: Step back and assess your recent improvements, tool trace, and overall "
    "codebase health. If the current improvement is complete and verified, search for a "
    "fresh prioritized list of next ideas and immediately start the #1 item; otherwise "
    "finish and verify the current work."
)


def _autonomous_prompt(next_steps: bool, next_idea: bool, turn: int = 1) -> str:
    turn_idx = max(1, int(turn))
    review_turn = turn_idx % _AUTO_NEXT_REVIEW_INTERVAL == 0
    non_review_idx = (turn_idx - 1) - ((turn_idx - 1) // _AUTO_NEXT_REVIEW_INTERVAL)

    instructions = [
        "You are in AUTONOMOUS MODE. Continue without routine confirmation; the "
        "active tool permission policy still applies."
    ]
    if review_turn:
        if next_idea and not next_steps:
            instructions.append(_AUTO_NEXT_IDEA_REVIEW_TEMPLATE)
        elif next_steps and not next_idea:
            instructions.append(_AUTO_NEXT_STEPS_REVIEW_TEMPLATE)
        else:
            instructions.append(_AUTO_NEXT_STEPS_REVIEW_TEMPLATE)
            instructions.append(_AUTO_NEXT_IDEA_REVIEW_TEMPLATE)
    else:
        if next_steps:
            instructions.append(
                _AUTO_NEXT_STEPS_TEMPLATES[
                    non_review_idx % len(_AUTO_NEXT_STEPS_TEMPLATES)
                ]
            )
        if next_idea:
            instructions.append(
                _AUTO_NEXT_IDEA_TEMPLATES[
                    non_review_idx % len(_AUTO_NEXT_IDEA_TEMPLATES)
                ]
            )
    if next_steps and next_idea:
        instructions.append(
            "Finish active next steps first, then transition seamlessly into prioritized "
            "next-idea discovery and immediate execution. Repeat until interrupted."
        )
    return "\n\n".join(instructions)


def _goal_contract(goal: Goal, prompt: str | None) -> str:
    request = (prompt or "Continue the active goal.").strip()
    return (
        f'<active_goal id="{goal.id}">\n'
        f"{goal.objective}\n"
        "</active_goal>\n\n"
        "Work in verifiable checkpoints. Use the goal tool to record meaningful "
        "progress. Call goal complete only after the stopping condition is actually "
        "verified; call goal blocked only when further progress genuinely requires "
        "external input. Do not replace this objective with an unrelated backlog.\n\n"
        f"<current_request>\n{request}\n</current_request>"
    )


def _goal_continuation(goal: Goal) -> str:
    latest = ""
    if goal.progress:
        latest = str(goal.progress[-1].get("message") or "")
    checkpoint = f"\nLatest checkpoint: {latest}" if latest else ""
    return (
        f"Continue durable goal {goal.id}: {goal.objective}{checkpoint}\n"
        "Take the next concrete step, verify it, and record useful progress with the "
        "goal tool. Complete the goal only with evidence that its stopping condition "
        "has been met."
    )


def _plan_continuation(state: dict | None) -> str:
    """Inject open update_plan steps into goal loops (prime-agent-style checklist)."""
    if not isinstance(state, dict):
        return ""
    plan = state.get("plan")
    steps = plan.get("plan") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return ""
    lines = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "pending")
        step = str(item.get("step") or "").strip()
        if not step or status == "completed":
            continue
        mark = ">" if status == "in_progress" else "-"
        lines.append(f"{mark} [{status}] {step}")
    if not lines:
        return ""
    return (
        "\nActive plan (update_plan) — keep working the in_progress step, then advance:\n"
        + "\n".join(lines[:12])
    )
