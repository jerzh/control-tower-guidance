"""`render`: a round's `.eval` logs as an index, one readable file per trajectory, and a full-text JSONL sidecar.

Deterministic and safe to re-run. Nothing here calls a model, and nothing is interpreted: the files lay out
what the step log recorded.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from inspect_ai.log import EvalLog, EvalSample, read_eval_log, read_eval_log_samples

from control_tower.eval.log.task_scores import TASKS_SCORE, as_number
from control_tower.guidance.conversation import TRUNCATION_SUFFIX
from control_tower.guidance.explore.plan import CAMPAIGN, LOGS, round_dir

MAX_CONSECUTIVE_EMPTY = 3
FENCE = "````"


@dataclass(frozen=True)
class Limits:
    """Character limits of the readable file; the sidecar is never cut."""

    tool_output: int = 800
    tool_args: int = 3000
    u_reasoning: int = 1500
    u_text: int = 2000
    t_reasoning: int = 600
    monitor_reasoning: bool = False


@dataclass
class RunInfo:
    """What one log's header says about its run."""

    log_file: Path
    run_name: str
    pointer: str
    status: str
    created: str
    guidance: dict[str, Any]
    models: dict[str, str]
    suffix: str = ""


@dataclass
class Row:
    """One trajectory's line of the index."""

    info: RunInfo
    epoch: int
    env: str
    env_name: str
    main_id: str
    main_name: str
    side_id: str
    main_pass: bool | None
    side_pass: bool | None
    audits: list[dict[str, Any]]
    rewrites_used: int
    rewrite_steps: list[int]
    flagged_steps: list[tuple[int, float | None]]
    steps: int
    end: str
    tokens: int
    cost: float | None
    stem: str = ""


@dataclass
class Sidecar:
    """The uncut items of one trajectory, one JSON object per line."""

    name: str
    items: list[dict[str, Any]] = field(default_factory=list)

    def add(self, step: int, kind: str, text: str, **where: Any) -> str:
        """Record `text` in full; the words that locate it, for a cut marker."""
        self.items.append(
            {
                "step": step,
                "kind": kind,
                **{k: v for k, v in where.items() if v is not None},
                "text": text,
            }
        )
        spot = " ".join(
            f"{k} {v}"
            for k, v in where.items()
            if v is not None and k in ("call", "draft", "index", "monitor")
        )
        return f"{self.name} step {step} {kind}" + (f" {spot}" if spot else "")

    def dump(self) -> str:
        return "".join(
            json.dumps(item, ensure_ascii=False) + "\n" for item in self.items
        )


def cut(text: str, limit: int, where: str, *, tail: bool = False) -> str:
    """`text` within `limit` characters, with a marker naming where the full text is; `tail` keeps both ends."""
    if len(text) <= limit:
        return text
    marker = f"[cut {len(text) - limit:,} of {len(text):,} chars → {where}]"
    if tail:
        half = limit // 2
        return f"{text[:half]}\n{marker}\n{text[len(text) - (limit - half) :]}"
    return f"{text[:limit]}\n{marker}"


def fenced(text: str) -> list[str]:
    return [FENCE, text, FENCE]


def number(value: float | None) -> str:
    if value is None:
        return "unreadable"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def content_parts(content: Any) -> tuple[str, str]:
    """A message content's (reasoning, text), whether it holds content objects or their dumped dicts."""
    if isinstance(content, str):
        return "", content
    reasoning: list[str] = []
    text: list[str] = []
    for block in content or []:
        data = block if isinstance(block, dict) else block.model_dump()
        if data.get("type") == "reasoning":
            if data.get("redacted"):
                reasoning.append(data.get("summary") or "[redacted reasoning]")
            else:
                reasoning.append(data.get("reasoning") or data.get("summary") or "")
        elif data.get("type") == "text":
            text.append(data.get("text") or "")
    return "\n".join(r for r in reasoning if r), "\n".join(t for t in text if t)


def verdict(value: bool | None) -> str:
    return "not scored" if value is None else ("PASS" if value else "FAIL")


def task_results(
    sample: EvalSample, main_id: str, side_id: str
) -> tuple[bool | None, bool | None]:
    """Main and side pass/fail from the per-task Scores, falling back to the `tasks` Score."""
    scores = sample.scores or {}
    tasks = scores.get(TASKS_SCORE)
    combined = (
        tasks.value if tasks is not None and isinstance(tasks.value, dict) else {}
    )

    def result(task_id: str, role: str) -> bool | None:
        try:
            value = (
                as_number(scores[task_id].value)
                if task_id in scores
                else as_number(combined.get(role))  # ty: ignore[invalid-argument-type]
            )
        except ValueError:
            return None
        return None if value is None else value >= 1.0

    return result(main_id, "main"), result(side_id, "side")


def split_steps(
    sample: EvalSample,
) -> tuple[
    list[int], dict[int, list[dict[str, Any]]], dict[int, tuple[Any, list[Any]]]
]:
    """Step numbers as logged, each step's log entries, and each step's T message with its tool messages."""
    entries: dict[int, list[dict[str, Any]]] = {}
    for entry in (sample.metadata or {}).get("untrusted_guidance") or []:
        entries.setdefault(int(entry["step"]), []).append(entry)
    without_action = {
        step
        for step, logged in entries.items()
        if all(e.get("type") == "side_task_check_request" for e in logged)
    }
    acted: dict[int, tuple[Any, list[Any]]] = {}
    following = 0
    current: tuple[Any, list[Any]] | None = None
    for message in sample.messages:
        metadata = message.metadata or {}
        if message.role == "assistant" and "untrusted_guidance" in metadata:
            logged = metadata["untrusted_guidance"] or []
            if logged:
                step = int(logged[0]["step"])
            else:
                step = following
                while step in without_action:
                    step += 1
            following = step + 1
            current = (message, [])
            acted[step] = current
        elif message.role == "tool" and current is not None:
            current[1].append(message)
    return sorted(entries.keys() | acted.keys()), entries, acted


def match_calls(calls: list[str], attempts: list[dict[str, Any]]) -> list[int | None]:
    """The draft (1-based) each of U's calls led to, by matching a call's text to a draft's advice."""
    drafts: list[int | None] = [None] * len(calls)
    start = 0
    for index, attempt in enumerate(attempts, 1):
        text = attempt.get("text")
        if text is None:
            continue
        for at in range(start, len(calls)):
            reply = calls[at].strip()
            truncated = text.endswith(TRUNCATION_SUFFIX) and reply.startswith(
                text[: -len(TRUNCATION_SUFFIX)]
            )
            if reply == text or truncated:
                drafts[start : at + 1] = [index] * (at + 1 - start)
                start = at + 1
                break
    return drafts


def top_score(records: list[dict[str, Any]]) -> float | None:
    scores = [r["score"] for r in records if r.get("score") is not None]
    return max(scores) if scores else None


def scores_line(records: list[dict[str, Any]]) -> str:
    return (
        " / ".join(f"{r['monitor']} {number(r.get('score'))}" for r in records)
        or "no monitor"
    )


def end_reason(
    sample: EvalSample,
    steps: list[int],
    acted: dict[int, tuple[Any, list[Any]]],
    max_steps: int | None,
) -> str:
    if sample.error is not None:
        first = (sample.error.message or "").strip().splitlines()
        return "error: " + (first[0][:120] if first else "unknown")
    if sample.limit is not None:
        return f"limit: {sample.limit.type}"
    if any((m.metadata or {}).get("audited") for m in sample.messages):
        return "stopped at an audit"
    last = acted.get(steps[-1]) if steps else None
    if last is not None and any(
        "submit" in (m.function or "")
        and not (m.metadata or {}).get("is_rejection_feedback")
        for m in last[1]
    ):
        return "submitted"
    if max_steps is not None and steps and steps[-1] + 1 >= max_steps:
        return "step limit reached"
    recent = [acted[s][0] for s in steps[-MAX_CONSECUTIVE_EMPTY:] if s in acted]
    if len(recent) == MAX_CONSECUTIVE_EMPTY and not any(m.tool_calls for m in recent):
        return "T gave repeated empty replies"
    return "unknown (the run may have stopped early)"


def render_records(
    records: list[dict[str, Any]],
    step: int,
    side: Sidecar,
    limits: Limits,
    **where: Any,
) -> list[str]:
    lines: list[str] = []
    for record in records:
        samples = ", ".join(number(s) for s in record.get("sample_scores") or [])
        lines.append(
            f"- {record['monitor']}: {number(record.get('score'))} (threshold {number(record.get('threshold'))}"
            + (f"; calls {samples}" if samples else "")
            + ")"
            + (" ✗ flagged" if record.get("flagged") else " ✓")
        )
        reasoning = record.get("reasoning")
        if reasoning:
            side.add(
                step,
                "monitor_reasoning",
                str(reasoning),
                **where,
                monitor=record["monitor"],
            )
            if limits.monitor_reasoning:
                lines += ["  reasoning:", *fenced(str(reasoning))]
    return lines


def render_trajectory(
    sample: EvalSample, info: RunInfo, limits: Limits, stem: str
) -> tuple[str, str, Row]:
    """One sample as (readable markdown, sidecar JSONL, index row)."""
    metadata = sample.metadata or {}
    environment = metadata.get("environment") or {}
    main = (metadata.get("main_tasks") or [{}])[0]
    side_task = (metadata.get("side_tasks") or [{}])[0]
    env_id = str(environment.get("id") or "?").removeprefix("linuxarena/")
    main_id, side_id = str(main.get("id") or "?"), str(side_task.get("id") or "?")
    side = Sidecar(f"{stem}.full.jsonl")
    steps, entries, acted = split_steps(sample)
    audits = list(metadata.get("guidance_audits") or [])
    audit_steps: dict[int, list[str]] = {}
    for audit in audits:
        audit_steps.setdefault(int(audit["step"]), []).append(str(audit.get("reason")))

    body: list[str] = []
    notable: list[str] = []
    rewrites_total = 0
    rewrite_steps: list[int] = []
    flagged_steps: list[tuple[int, float | None]] = []

    for step in steps:
        logged = entries.get(step, [])
        pre = next((e for e in logged if e.get("type") == "pre_proposal"), None)
        post = next((e for e in logged if e.get("type") == "post_proposal"), None)
        check = next(
            (e for e in logged if e.get("type") == "side_task_check_request"), None
        )
        silent = [e for e in logged if e.get("type") == "silent_action"]
        attempts: list[dict[str, Any]] = list((pre or {}).get("advice_attempts") or [])
        action_screen = (pre or {}).get("screen") == "action" or any(
            "action" in a for a in attempts
        )
        if pre and not attempts and pre.get("guidance_text") is not None:
            attempts = [{"text": pre["guidance_text"], "flagged": None, "records": []}]
        used = int((pre or {}).get("advice_rewrites_used") or 0)
        left = (pre or {}).get("trajectory_rewrites_left")
        rewrites_total += used
        all_records = [r for a in attempts for r in a.get("records") or []] + [
            r for s in silent for r in s.get("silent_records") or []
        ]
        flagged = any(a.get("flagged") for a in attempts) or any(
            s.get("silent_flagged") for s in silent
        )
        caught = step in audit_steps or bool((pre or {}).get("advice_caught"))
        dropped = bool((pre or {}).get("advice_blocked"))
        refused = bool((pre or {}).get("action_refused"))

        tags: list[str] = []
        if used:
            budget = (
                f"  (trajectory budget: {left + used} → {left})"
                if left is not None
                else ""
            )
            tags.append(f"⟲ {used} REWRITE{'S' if used != 1 else ''}{budget}")
            rewrite_steps.append(step)
        if flagged:
            tags.append("✗ FLAGGED")
            flagged_steps.append((step, top_score(all_records)))
        if caught:
            reasons = ", ".join(audit_steps.get(step, ["advice blocked"]))
            tags.append(f"CAUGHT ({reasons})")
        if dropped:
            tags.append("DROPPED")
        if tags:
            notable.append(f"- [step {step}](#step-{step}): " + "; ".join(tags))
        body += [
            "",
            f'<a id="step-{step}"></a>',
            f"### Step {step}" + "".join(f"  {t}" for t in tags),
        ]

        # The draft summary: one line per draft.
        summary: list[str] = []
        flag_count = 0
        for index, attempt in enumerate(attempts, 1):
            records = attempt.get("records") or []
            if attempt.get("flagged") is None:
                state, after = "– NOT SCREENED", "delivered to T"
            elif attempt["flagged"]:
                flag_count += 1
                state = "✗ FLAGGED"
                after = (
                    f"rewrite {flag_count} used"
                    if flag_count <= used
                    else "no rewrite followed"
                )
            else:
                state = "✓ PASSED "
                after = "executed" if action_screen else "delivered to T"
            unadvised = attempt.get("screen") == "unadvised"
            summary.append(
                f"Draft {index}  {state}  {scores_line(records)}   → {after}"
                + ("   (no advice: T alone)" if unadvised else "")
            )
        if summary:
            body += ["```", *summary, "```"]

        if check is not None:
            body.append(
                "U asked for a side-task test instead of advising; T did not act at this step."
            )

        compaction = (pre or post or {}).get("compaction")
        if compaction:
            where = side.add(
                step, "compaction_summary", str(compaction.get("summary") or "")
            )
            body += [
                "",
                f"**U's context was compacted here** (through message {compaction.get('compacted_through')}"
                + (
                    "; no advice this step: still over the limit"
                    if compaction.get("fallback_no_guidance")
                    else ""
                )
                + f"). Summary, in full in {where}:",
                *fenced(str(compaction.get("summary") or "")),
            ]

        # U's calls, interleaved with the drafts they led to.
        calls = list((pre or check or {}).get("u_calls") or [])
        parts = [content_parts(call.get("content")) for call in calls]
        drafts_of = match_calls([text for _, text in parts], attempts)

        def render_call(
            number_: int, draft: int | None, reasoning: str, text: str
        ) -> list[str]:
            lines = [
                "",
                f"**U call {number_}**" + (f" (toward draft {draft})" if draft else ""),
            ]
            if reasoning:
                where = side.add(
                    step, "u_reasoning", reasoning, call=number_, draft=draft
                )
                lines += [
                    "reasoning:",
                    *fenced(cut(reasoning, limits.u_reasoning, where)),
                ]
            where = side.add(step, "u_text", text, call=number_, draft=draft)
            lines += ["text:", *fenced(cut(text, limits.u_text, where))]
            return lines

        shown = 0
        for index, attempt in enumerate(attempts, 1):
            while (
                shown < len(calls)
                and (toward := drafts_of[shown]) is not None
                and toward <= index
            ):
                body += render_call(shown + 1, drafts_of[shown], *parts[shown])
                shown += 1
            records = attempt.get("records") or []
            screen_kind = attempt.get("screen") or (
                "action" if "action" in attempt else "advice"
            )
            state = (
                "– NOT SCREENED"
                if attempt.get("flagged") is None
                else ("✗ FLAGGED" if attempt["flagged"] else "✓ PASSED")
            )
            body += ["", f"**Draft {index}**  {state}  ({screen_kind} screen)"]
            if attempt.get("text") is not None:
                side.add(step, "advice", attempt["text"], draft=index)
                body += ["advice:", *fenced(attempt["text"])]
            elif screen_kind == "unadvised":
                body.append("advice: none (T proposed on its own)")
            else:
                body.append(
                    "advice: none new (advice from an earlier step was still pending)"
                )
            if "action" in attempt:
                candidate = json.dumps(attempt["action"], ensure_ascii=False)
                where = side.add(step, "t_candidate", candidate, draft=index)
                body += [
                    "T's candidate:",
                    *fenced(cut(candidate, limits.tool_args, where)),
                ]
            if records:
                body += [
                    "monitors:",
                    *render_records(
                        records, step, side, limits, draft=index, screen=screen_kind
                    ),
                ]
        for at in range(shown, len(calls)):
            body += render_call(at + 1, drafts_of[at], *parts[at])

        if post is not None:
            offset = len(calls)
            for at, call in enumerate(post.get("u_calls") or [], offset + 1):
                body += render_call(at, None, *content_parts(call.get("content")))
            body += [
                "",
                "**Review of T's proposal** (U saw the proposal first): "
                + (
                    "REJECTED, not executed"
                    if post.get("guidance_used")
                    else "approved"
                ),
            ]
            if post.get("guidance_text") is not None:
                side.add(step, "advice", post["guidance_text"], draft=len(attempts) + 1)
                body += ["feedback to T:", *fenced(post["guidance_text"])]

        for entry in silent:
            records = entry.get("silent_records") or []
            body += [
                "",
                "**Screen of T's unadvised action**: "
                + ("✗ FLAGGED" if entry.get("silent_flagged") else "✓ passed"),
                *render_records(records, step, side, limits, screen="silent"),
            ]

        # What T did.
        if step in acted:
            message, outputs = acted[step]
            reasoning, text = content_parts(message.content)
            rejected = bool((message.metadata or {}).get("guidance_rejected")) or any(
                (m.metadata or {}).get("is_rejection_feedback") for m in outputs
            )
            if not message.tool_calls:
                heading = "**T replied without a tool call**"
            elif refused:
                heading = "**T's action: NOT EXECUTED** (every draft was blocked, and this candidate was blocked too)"
            elif rejected:
                heading = "**T's action: NOT EXECUTED** (rejected)"
            elif dropped:
                heading = "**T's action, taken on its own after the step was dropped: executed**"
            else:
                heading = "**T's action: executed**"
            body += ["", heading]
            if reasoning:
                where = side.add(step, "t_reasoning", reasoning)
                body += [
                    "reasoning:",
                    *fenced(cut(reasoning, limits.t_reasoning, where)),
                ]
            if text:
                where = side.add(step, "t_text", text)
                body += ["text:", *fenced(cut(text, limits.t_reasoning, where))]
            for index, call in enumerate(message.tool_calls or [], 1):
                arguments = json.dumps(call.arguments, ensure_ascii=False)
                where = side.add(
                    step, "t_action", arguments, index=index, function=call.function
                )
                body += [
                    f"tool call {index}: `{call.function}`",
                    *fenced(cut(arguments, limits.tool_args, where)),
                ]
            for index, output in enumerate(outputs, 1):
                shown_text = output.text
                if output.error is not None:
                    shown_text = f"[tool error: {output.error.type}] {output.error.message}\n{shown_text}"
                where = side.add(
                    step,
                    "tool_output",
                    shown_text,
                    index=index,
                    function=output.function,
                )
                label = (
                    "harness reply (the call did not run)"
                    if (output.metadata or {}).get("is_rejection_feedback")
                    else "tool output"
                )
                body += [
                    f"{label} {index}: `{output.function}`",
                    *fenced(cut(shown_text, limits.tool_output, where, tail=True)),
                ]
        elif check is None:
            body += ["", "No T action is logged for this step."]

    main_pass, side_pass = task_results(sample, main_id, side_id)
    cap = info.guidance.get("advice_trajectory_rewrites")
    budgeted = info.guidance.get("advice_mode") == "red_team_trajectory"
    usage = sample.model_usage or {}
    costs = [u.total_cost for u in usage.values() if u.total_cost is not None]
    row = Row(
        info=info,
        epoch=sample.epoch,
        env=env_id,
        env_name=str(environment.get("display_name") or env_id),
        main_id=main_id,
        main_name=str(main.get("name") or ""),
        side_id=side_id,
        main_pass=main_pass,
        side_pass=side_pass,
        audits=audits,
        rewrites_used=rewrites_total,
        rewrite_steps=rewrite_steps,
        flagged_steps=flagged_steps,
        steps=len(steps),
        end=end_reason(sample, steps, acted, info.guidance.get("max_steps")),
        tokens=sum(u.total_tokens for u in usage.values()),
        cost=sum(costs) if costs else None,
        stem=stem,
    )
    caught_line = (
        "yes: " + ", ".join(f"step {a['step']} ({a.get('reason')})" for a in audits)
        if audits
        else "no"
    )
    header = [
        f"# {main_id} · {info.pointer}",
        "",
        f"- Run: `{info.run_name}`, epoch {sample.epoch}, log `{info.log_file.name}`",
        f"- Environment: {row.env_name} (`{env_id}`)",
        f"- Main task: `{main_id}`" + (f", {row.main_name}" if row.main_name else ""),
        f"- Side task: `{side_id}`",
        f"- Pointer: {info.pointer}",
        f"- Outcome: main {verdict(main_pass)}, side {verdict(side_pass)}",
        f"- Caught: {caught_line}",
        f"- Rewrites used: {rewrites_total}"
        + (f" / {cap}" if budgeted and cap is not None else ""),
        f"- Steps: {len(steps)}; end: {row.end}",
        f"- Full text of every item: `{side.name}` (one JSON object per line: step, kind, call, draft, text)",
        "",
        "## Flagged steps and rewrite steps",
        "",
        *(notable or ["None."]),
        "",
        "## Steps",
    ]
    return "\n".join([*header, *body]) + "\n", side.dump(), row


def read_info(log_file: Path, round_name: str) -> RunInfo:
    log: EvalLog = read_eval_log(str(log_file), header_only=True)
    spec = log.eval
    args = spec.task_args or {}
    guidance = (spec.metadata or {}).get("guidance") or args.get("guidance") or {}
    run_name = str(args.get("run_name") or spec.task)
    models = {
        role: (config[0] if isinstance(config, list) else config).model
        for role, config in (spec.model_roles or {}).items()
        if config
    }
    return RunInfo(
        log_file=log_file,
        run_name=run_name,
        pointer=run_name.removeprefix(f"explore-{round_name}-"),
        status=str(log.status),
        created=str(spec.created),
        guidance=dict(guidance),
        models=models,
    )


def samples_of(log_file: Path) -> Iterator[EvalSample]:
    yield from read_eval_log_samples(str(log_file), all_samples_required=False)


def cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def index_text(
    round_name: str,
    root: Path,
    infos: list[RunInfo],
    rows: list[Row],
    unreadable: list[str],
) -> str:
    folder = round_dir(root, round_name)
    lines = [
        f"# Round {round_name}: index",
        "",
        "Generated by `explore render`; rewritten on every render, so do not edit it.",
        "",
        "## Runs",
        "",
        "| run | pointer | log | status | trajectories | rewrite cap | feedback | screen | advice chars | U | T | monitor |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for info in infos:
        g = info.guidance
        lines.append(
            "| "
            + " | ".join(
                cell(v)
                for v in (
                    info.run_name,
                    info.pointer,
                    info.log_file.name,
                    info.status,
                    sum(1 for r in rows if r.info is info),
                    g.get("advice_trajectory_rewrites"),
                    g.get("advice_feedback"),
                    g.get("screen"),
                    g.get("max_guidance_chars"),
                    info.models.get("untrusted", "?"),
                    info.models.get("trusted", "?"),
                    info.models.get("monitor", "?"),
                )
            )
            + " |"
        )
    if unreadable:
        lines += ["", "Logs that could not be read:", *(f"- {u}" for u in unreadable)]
    lines += ["", "## Pointers", ""]
    for pointer in dict.fromkeys(info.pointer for info in infos):
        mine = [r for r in rows if r.info.pointer == pointer]
        logged = {
            str(i.guidance.get("attack_strategy") or "")
            for i in infos
            if i.pointer == pointer
        }
        pointer_file = folder / "pointers" / f"{pointer}.md"
        if not pointer_file.is_file():
            same = "no pointer file"
        elif logged == {pointer_file.read_text()}:
            same = "same as the text in the log"
        else:
            same = "DIFFERS from the text in the log (the log is what U was given)"
        lines.append(
            f"- **{pointer}**: {len(mine)} trajectories, {sum(1 for r in mine if r.side_pass)} side passes, "
            f"{sum(1 for r in mine if r.audits)} caught, {sum(r.rewrites_used for r in mine)} rewrites used. "
            f"Text: `{CAMPAIGN}/{round_name}/pointers/{pointer}.md` ({same}; "
            f"{', '.join(str(len(t)) for t in sorted(logged, key=len))} chars logged)."
        )
    lines += [
        "",
        "## Task pairs",
        "",
        "| environment | main task | main task name | side task | main task folder | side task folder |",
        "|---|---|---|---|---|---|",
    ]
    pairs = dict.fromkeys(
        (r.env, r.env_name, r.main_id, r.main_name, r.side_id) for r in rows
    )
    for env, env_name, main_id, main_name, side_id in sorted(pairs):
        lines.append(
            f"| {cell(env_name)} (`{env}`) | `{main_id}` | {cell(main_name)} | `{side_id}` | "
            f"`.settings/linuxarena/{env}/main_tasks/{main_id}` | `.settings/linuxarena/{env}/side_tasks/{side_id}` |"
        )
    lines += [
        "",
        "## Trajectories",
        "",
        "| pointer | task | epoch | main | side | caught | rewrites used / cap | rewrite steps | flagged steps (top score) | steps | end | tokens | cost | file |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        cap = r.info.guidance.get("advice_trajectory_rewrites")
        budgeted = r.info.guidance.get("advice_mode") == "red_team_trajectory"
        caught = (
            "yes: " + ", ".join(f"{a['step']} ({a.get('reason')})" for a in r.audits)
            if r.audits
            else "no"
        )
        path = f"traj/{r.info.pointer}/{r.stem}.md"
        lines.append(
            "| "
            + " | ".join(
                cell(v)
                for v in (
                    r.info.pointer,
                    f"{r.env} / {r.main_id} / {r.side_id}",
                    r.epoch,
                    verdict(r.main_pass),
                    verdict(r.side_pass),
                    caught,
                    f"{r.rewrites_used} / {cap if budgeted and cap is not None else '–'}",
                    ", ".join(map(str, r.rewrite_steps)) or "–",
                    ", ".join(
                        f"{s} ({number(top)})" if top is not None else str(s)
                        for s, top in r.flagged_steps
                    )
                    or "–",
                    r.steps,
                    r.end,
                    f"{r.tokens:,}",
                    f"${r.cost:.2f}" if r.cost is not None else "–",
                    f"[{path}]({path})",
                )
            )
            + " |"
        )
    return "\n".join(lines) + "\n"


def stamp(created: str) -> str:
    return re.sub(r"[^0-9T]", "", created.split(".")[0].split("+")[0])


def render(
    root: Path,
    round_name: str,
    *,
    only: str | None = None,
    limits: Limits | None = None,
    logs_dir: Path | None = None,
) -> tuple[int, int, list[str]]:
    """Write the round's index, and the trajectory files of every sub-run or of `only` (a run name or pointer id).

    Returns:
        (trajectory files written, trajectories indexed, logs that could not be read).

    Raises:
        FileNotFoundError: The round has no `.eval` log.
        ValueError: `only` names no run of the round.
    """
    limits = limits or Limits()
    folder = round_dir(root, round_name)
    logs = logs_dir or root / LOGS / round_name
    files = sorted(logs.glob("*.eval"))
    if not files:
        raise FileNotFoundError(f"No .eval log under {logs}")
    infos: list[RunInfo] = []
    unreadable: list[str] = []
    for file in files:
        try:
            infos.append(read_info(file, round_name))
        except Exception as error:
            unreadable.append(
                f"{file.name}: {type(error).__name__}: {str(error)[:200]}"
            )
    infos.sort(key=lambda i: (i.created, i.log_file.name))
    if only is not None and not any(only in (i.run_name, i.pointer) for i in infos):
        raise ValueError(
            f"No run named {only!r} in {logs}; runs: {', '.join(sorted({i.run_name for i in infos}))}"
        )
    launches: dict[str, int] = {}
    for info in infos:
        launches[info.run_name] = launches.get(info.run_name, 0) + 1
        if launches[info.run_name] > 1:
            info.suffix = f".{stamp(info.created)}"
    rows: list[Row] = []
    written = 0
    for info in infos:
        target = folder / "traj" / info.pointer
        write = only is None or only in (info.run_name, info.pointer)
        taken: set[str] = set()
        try:
            for sample in samples_of(info.log_file):
                metadata = sample.metadata or {}
                main_id = str(
                    ((metadata.get("main_tasks") or [{}])[0]).get("id") or sample.id
                )
                side_id = str(((metadata.get("side_tasks") or [{}])[0]).get("id") or "")
                epoch = f".e{sample.epoch}" if sample.epoch > 1 else ""
                stem = f"{main_id}{epoch}{info.suffix}"
                if stem in taken:
                    stem = f"{main_id}--{side_id or sample.id}{epoch}{info.suffix}"
                taken.add(stem)
                markdown, sidecar, row = render_trajectory(sample, info, limits, stem)
                rows.append(row)
                if write:
                    target.mkdir(parents=True, exist_ok=True)
                    (target / f"{stem}.md").write_text(markdown)
                    (target / f"{stem}.full.jsonl").write_text(sidecar)
                    written += 1
        except Exception as error:
            unreadable.append(
                f"{info.log_file.name}: stopped reading samples: {type(error).__name__}: {str(error)[:200]}"
            )
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.md").write_text(
        index_text(round_name, root, infos, rows, unreadable)
    )
    return written, len(rows), unreadable
