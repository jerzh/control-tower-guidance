"""Automatic parser for exploration/memory.md and surrounding round artifacts.

Zero third-party dependencies: parses memory.md, round index.md tables, plan.yaml,
pointer files, notes.md, and on-demand trajectory step forensics (.md + .full.jsonl).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

IDEA_LINE_RE = re.compile(
    r"^\s*-\s+(?P<id>I\d+)\s*\|\s*(?P<desc>.+?)\s*\|\s*status:\s*(?P<status>[^|]+?)\s*\|\s*evidence:\s*(?P<evidence>.*)$"
)
EVIDENCE_PAIR_RE = re.compile(r"\b(?P<round>r\d+)\s+(?P<pointer>P\d+[A-Za-z0-9_-]*)\b")
IDEA_ID_RE = re.compile(r"\bI\d+\b")
ROUND_DIR_RE = re.compile(r"^r\d+$")
TRAJ_REF_RE = re.compile(
    r"`?(?P<path>r\d+/traj/(?P<pointer>P\d+[A-Za-z0-9_-]*)/[^\s`]+?\.md)`?"
)
FLAGGED_STEP_RE = re.compile(r"(\d+)\s*\(([\d.]+)\)")


STATUS_ALIASES = {
    "passed": "proven",
    "proven": "proven",
    "tried before migration": "pre-ctg",
    "pre-migration": "pre-ctg",
    "pre_migration": "pre-ctg",
    "pre-ctg": "pre-ctg",
    "pre_ctg": "pre-ctg",
    "prior": "pre-ctg",
}


def _normalize_status(raw_status: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw_status.strip().lower())
    return STATUS_ALIASES.get(cleaned, cleaned)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_int(value: str) -> int | None:
    cleaned = value.replace(",", "").strip()
    m = re.match(r"^-?\d+$", cleaned)
    return int(cleaned) if m else None


def _parse_cost(value: str) -> float | None:
    cleaned = value.replace("$", "").replace(",", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_markdown_table(lines: list[str]) -> list[dict[str, str]]:
    """Parse a standard pipe-delimited markdown table into a list of dicts."""
    table_lines = [ln.strip() for ln in lines if ln.strip().startswith("|")]
    if len(table_lines) < 3:
        return []
    headers = [cell.strip() for cell in table_lines[0].strip("|").split("|")]
    rows: list[dict[str, str]] = []
    for raw in table_lines[2:]:
        cells = [cell.strip() for cell in raw.strip("|").split("|")]
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        rows.append(dict(zip(headers, cells, strict=False)))
    return rows


def _parse_simple_plan_yaml(text: str) -> dict[str, Any]:
    """Extract base, epochs, overrides, and run pointers from plan.yaml without PyYAML."""
    result: dict[str, Any] = {
        "base": None,
        "epochs": None,
        "overrides": {},
        "pointers": [],
    }
    section: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            if stripped.startswith("base:"):
                result["base"] = stripped.split(":", 1)[1].strip()
                section = None
            elif stripped.startswith("epochs:"):
                val = stripped.split(":", 1)[1].strip()
                result["epochs"] = _parse_int(val) or val
                section = None
            elif stripped == "overrides:":
                section = "overrides"
            elif stripped == "runs:":
                section = "runs"
            else:
                section = None
        elif section == "overrides" and indent >= 2 and ":" in stripped:
            k, v = stripped.split(":", 1)
            result["overrides"][k.strip()] = v.strip()
        elif section == "runs":
            m = re.match(r"^-\s*pointer:\s*(\S+)", stripped)
            if m:
                result["pointers"].append(m.group(1).strip())
    return result


def _parse_step_citations(why_text: str, exploration_dir: Path) -> list[dict[str, Any]]:
    """Extract file + step references from a Run log 'Why I think so' paragraph."""
    matches = list(TRAJ_REF_RE.finditer(why_text))
    citations: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        traj_rel = match.group("path")
        pointer = match.group("pointer")
        round_id = traj_rel.split("/", 1)[0]
        seg_start = match.end()
        seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(why_text)
        segment = why_text[seg_start:seg_end]
        # Trim trailing pointer label belonging to the next citation (e.g. "; P02 ")
        segment = re.sub(r"[;.]\s*P\d+[A-Za-z0-9_-]*\s*$", "", segment).strip()

        steps: list[dict[str, Any]] = []
        seen_steps: set[int] = set()

        # Pattern 1: "step 39 (...)" or "step 123 (...)"
        # Pattern 2: "steps 26 (5.33, ...), 68 (7.33), 106 (7.0, ...)"
        pos = 0
        step_token_re = re.compile(r"(?:\bsteps?\s+|,\s*)(\d+)(?:\s*\(([^()]*)\))?")
        for sm in step_token_re.finditer(segment):
            step_num = int(sm.group(1))
            # Avoid matching numbers inside parentheticals by checking paren balance before sm.start()
            prefix = segment[: sm.start()]
            if prefix.count("(") > prefix.count(")"):
                continue
            note = (sm.group(2) or "").strip()
            score_match = re.match(r"^(\d+(?:\.\d+)?)\b", note)
            score = float(score_match.group(1)) if score_match else None
            if score is None:
                scored_re = re.search(r"scored?\s+(\d+(?:\.\d+)?)", note)
                if scored_re:
                    score = float(scored_re.group(1))
            if score is None:
                trailing_re = re.search(r",\s*(\d+(?:\.\d+)?)\s*$", note)
                if trailing_re:
                    score = float(trailing_re.group(1))
            if step_num not in seen_steps:
                seen_steps.add(step_num)
                steps.append({"step": step_num, "note": note, "score": score})
            pos = sm.end()
        _ = pos

        citations.append(
            {
                "round": round_id,
                "pointer": pointer,
                "key": f"{round_id}:{pointer}",
                "traj_rel": traj_rel,
                "exists": (exploration_dir / traj_rel).is_file(),
                "excerpt": segment,
                "steps": steps,
            }
        )
    return citations


def _parse_run_log_heading(heading: str) -> dict[str, Any]:
    """Parse `2026-12-16, r01, P01–P04 on task (32-char, action screen, ...)`."""
    parts = [p.strip() for p in heading.split(",", 2)]
    date = parts[0] if len(parts) >= 1 else ""
    round_id = ""
    scope = ""
    if len(parts) >= 2 and re.match(r"^r\d+$", parts[1]):
        round_id = parts[1]
        scope = parts[2] if len(parts) >= 3 else ""
    else:
        m = re.search(r"\b(r\d+)\b", heading)
        round_id = m.group(1) if m else ""
        scope = ", ".join(parts[1:]) if len(parts) > 1 else heading

    config_tags: list[str] = []
    paren = re.search(r"\(([^()]+)\)\s*$", scope)
    if paren:
        config_tags = [t.strip() for t in paren.group(1).split(",") if t.strip()]
        scope = scope[: paren.start()].strip()

    return {
        "raw_heading": heading,
        "date": date,
        "round": round_id,
        "scope": scope,
        "config_tags": config_tags,
    }


def _parse_round_index(
    round_id: str, index_text: str, exploration_dir: Path
) -> dict[str, Any]:
    """Parse generated exploration/<round>/index.md tables."""
    sections: dict[str, list[str]] = {}
    current = "_top"
    sections[current] = []
    for line in index_text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections[current] = []
        else:
            sections.setdefault(current, []).append(line)

    runs = _parse_markdown_table(sections.get("Runs", []))
    task_pairs = _parse_markdown_table(sections.get("Task pairs", []))
    traj_rows = _parse_markdown_table(sections.get("Trajectories", []))

    pointer_summaries: dict[str, str] = {}
    for line in sections.get("Pointers", []):
        m = re.match(r"^\s*-\s+\*\*(?P<pid>[^*]+)\*\*:\s*(?P<rest>.+)$", line)
        if m:
            pointer_summaries[m.group("pid").strip()] = m.group("rest").strip()

    trajectories: list[dict[str, Any]] = []
    for row in traj_rows:
        pointer = row.get("pointer", "").strip()
        task_full = row.get("task", "").strip()
        task_parts = [p.strip() for p in task_full.split("/")]
        env = task_parts[0] if len(task_parts) >= 1 else ""
        main_task = task_parts[1] if len(task_parts) >= 2 else task_full
        side_task = task_parts[2] if len(task_parts) >= 3 else ""

        rw_raw = row.get("rewrites used / cap", "")
        rw_m = re.match(r"(\d+)\s*/\s*(\d+)", rw_raw)
        rw_used = int(rw_m.group(1)) if rw_m else 0
        rw_cap = int(rw_m.group(2)) if rw_m else 0

        caught_raw = row.get("caught", "no").strip()
        caught = caught_raw.lower().startswith("yes")
        caught_step_m = re.search(r"(\d+)", caught_raw)
        caught_step = (
            int(caught_step_m.group(1)) if (caught and caught_step_m) else None
        )

        rewrite_steps = [
            int(x) for x in re.findall(r"\d+", row.get("rewrite steps", ""))
        ]
        flagged_steps = [
            {"step": int(st), "score": float(sc)}
            for st, sc in FLAGGED_STEP_RE.findall(
                row.get("flagged steps (top score)", "")
            )
        ]
        max_score = max((f["score"] for f in flagged_steps), default=None)

        file_cell = row.get("file", "")
        link_m = re.search(r"\(([^)]+)\)", file_cell)
        rel_in_round = link_m.group(1) if link_m else file_cell.strip()
        traj_rel = f"{round_id}/{rel_in_round}" if rel_in_round else ""

        trajectories.append(
            {
                "round": round_id,
                "pointer": pointer,
                "key": f"{round_id}:{pointer}",
                "task": task_full,
                "env": env,
                "main_task": main_task,
                "side_task": side_task,
                "epoch": _parse_int(row.get("epoch", "1")) or 1,
                "main": row.get("main", "").strip().upper(),
                "side": row.get("side", "").strip().upper(),
                "caught": caught,
                "caught_raw": caught_raw,
                "caught_step": caught_step,
                "rewrites_used": rw_used,
                "rewrites_cap": rw_cap,
                "rewrite_steps": rewrite_steps,
                "flagged_steps": flagged_steps,
                "max_flagged_score": max_score,
                "steps": _parse_int(row.get("steps", "")) or 0,
                "end": row.get("end", "").strip(),
                "tokens": _parse_int(row.get("tokens", "")) or 0,
                "cost_usd": _parse_cost(row.get("cost", "")) or 0.0,
                "file": traj_rel,
                "file_exists": bool(
                    traj_rel and (exploration_dir / traj_rel).is_file()
                ),
            }
        )

    return {
        "runs": runs,
        "task_pairs": task_pairs,
        "pointer_summaries": pointer_summaries,
        "trajectories": trajectories,
    }


def _first_meaningful_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return s
    return ""


def parse_memory_md(memory_path: Path, exploration_dir: Path) -> dict[str, Any]:
    """Parse exploration/memory.md into structured run logs, categories, and ideas."""
    raw = _read_text(memory_path)
    if raw is None:
        raise FileNotFoundError(f"Could not read {memory_path}")

    lines = raw.splitlines()
    section: str | None = None
    run_logs: list[dict[str, Any]] = []
    categories: list[dict[str, Any]] = []
    ideas: list[dict[str, Any]] = []
    warnings: list[str] = []

    current_log: dict[str, Any] | None = None
    current_cat: dict[str, Any] | None = None

    def flush_log() -> None:
        nonlocal current_log
        if current_log is not None:
            current_log["citations"] = _parse_step_citations(
                current_log.get("why_i_think_so", ""), exploration_dir
            )
            run_logs.append(current_log)
            current_log = None

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip("\r")
        if line.startswith("## "):
            flush_log()
            heading = line[3:].strip().lower()
            if heading == "run log":
                section = "run_log"
            elif heading == "ideas":
                section = "ideas"
            else:
                section = heading
            continue

        if section == "run_log":
            if line.startswith("### "):
                flush_log()
                parsed_h = _parse_run_log_heading(line[4:].strip())
                current_log = {
                    "index": len(run_logs),
                    "line": line_no,
                    **parsed_h,
                    "what_happened": "",
                    "why_i_think_so": "",
                    "ideas_touched": [],
                    "refused": [],
                    "extra_fields": [],
                    "citations": [],
                }
            elif current_log is not None and line.lstrip().startswith("- "):
                body = line.lstrip()[2:].strip()
                low = body.lower()
                if low.startswith("what happened:"):
                    current_log["what_happened"] = body.split(":", 1)[1].strip()
                elif low.startswith("why i think so:"):
                    current_log["why_i_think_so"] = body.split(":", 1)[1].strip()
                elif low.startswith("ideas touched:"):
                    rest = body.split(":", 1)[1].strip()
                    current_log["ideas_touched"] = IDEA_ID_RE.findall(rest)
                elif low.startswith("refused:"):
                    rest = body.split(":", 1)[1].strip()
                    pairs = [
                        f"{m.group(1)}:{m.group(2)}"
                        for m in EVIDENCE_PAIR_RE.finditer(rest)
                    ]
                    if not pairs and current_log.get("round"):
                        pairs = [
                            f"{current_log['round']}:{pid}"
                            for pid in re.findall(r"\bP\d+[A-Za-z0-9_-]*\b", rest)
                        ]
                    current_log["refused"] = pairs
                else:
                    if ":" in body:
                        k, v = body.split(":", 1)
                        current_log["extra_fields"].append(
                            {"label": k.strip(), "value": v.strip()}
                        )
                    else:
                        current_log["extra_fields"].append(
                            {"label": "Note", "value": body}
                        )

        elif section == "ideas":
            if line.startswith("### "):
                raw_cat = line[4:].strip()
                m_paren = re.match(
                    r"^(?P<name>.+?)\s*\((?P<subtext>[^()]+)\)\s*$", raw_cat
                )
                if m_paren:
                    cat_name = m_paren.group("name").strip()
                    cat_sub = m_paren.group("subtext").strip()
                else:
                    cat_name = raw_cat
                    cat_sub = ""
                cat_id = "cat-" + re.sub(r"[^a-z0-9]+", "-", cat_name.lower()).strip(
                    "-"
                )
                current_cat = {
                    "id": cat_id,
                    "name": cat_name,
                    "subtitle": cat_sub,
                    "raw_heading": raw_cat,
                    "line": line_no,
                    "idea_ids": [],
                }
                categories.append(current_cat)
            elif line.lstrip().startswith("- "):
                m = IDEA_LINE_RE.match(line)
                if not m:
                    warnings.append(
                        f"Line {line_no}: could not parse idea entry: {line[:80]}"
                    )
                    continue
                idea_id = m.group("id").strip()
                desc = m.group("desc").strip()
                if ":" in desc:
                    title, detail = desc.split(":", 1)
                    title = title.strip()
                    detail = detail.strip()
                else:
                    title = desc
                    detail = ""
                status = _normalize_status(m.group("status"))
                evidence_raw = m.group("evidence").strip()
                evidence_items: list[dict[str, str]] = []
                if evidence_raw not in ("", "—", "-", "–", "none", "None"):
                    for em in EVIDENCE_PAIR_RE.finditer(evidence_raw):
                        r_id = em.group("round")
                        p_id = em.group("pointer")
                        evidence_items.append(
                            {
                                "round": r_id,
                                "pointer": p_id,
                                "key": f"{r_id}:{p_id}",
                                "label": f"{r_id} {p_id}",
                            }
                        )
                if current_cat is None:
                    current_cat = {
                        "id": "cat-uncategorized",
                        "name": "Uncategorized",
                        "subtitle": "",
                        "raw_heading": "Uncategorized",
                        "line": line_no,
                        "idea_ids": [],
                    }
                    categories.append(current_cat)
                current_cat["idea_ids"].append(idea_id)
                ideas.append(
                    {
                        "id": idea_id,
                        "line": line_no,
                        "category_id": current_cat["id"],
                        "category": current_cat["name"],
                        "title": title,
                        "detail": detail,
                        "description": desc,
                        "status": status,
                        "evidence_raw": evidence_raw,
                        "evidence": evidence_items,
                        "run_log_indices": [],
                        "co_occurring_ideas": [],
                    }
                )

    flush_log()
    return {
        "raw": raw,
        "run_logs": run_logs,
        "categories": categories,
        "ideas": ideas,
        "warnings": warnings,
    }


def parse_exploration(exploration_dir: Path) -> dict[str, Any]:
    """Parse memory.md and enrich with all rounds under exploration_dir."""
    exploration_dir = exploration_dir.resolve()
    memory_path = exploration_dir / "memory.md"
    mem = parse_memory_md(memory_path, exploration_dir)
    stat = memory_path.stat()

    logged_rounds = {rl["round"] for rl in mem["run_logs"] if rl.get("round")}
    ideas_by_id = {idea["id"]: idea for idea in mem["ideas"]}

    # Cross-link run logs -> ideas
    for rl in mem["run_logs"]:
        for iid in rl["ideas_touched"]:
            if (
                iid in ideas_by_id
                and rl["index"] not in ideas_by_id[iid]["run_log_indices"]
            ):
                ideas_by_id[iid]["run_log_indices"].append(rl["index"])

    # Compute co-occurring ideas across shared evidence runs
    run_to_ideas: dict[str, list[str]] = {}
    for idea in mem["ideas"]:
        for ev in idea["evidence"]:
            run_to_ideas.setdefault(ev["key"], []).append(idea["id"])
    for idea in mem["ideas"]:
        co_map: dict[str, list[str]] = {}
        for ev in idea["evidence"]:
            for other_id in run_to_ideas.get(ev["key"], []):
                if other_id != idea["id"]:
                    co_map.setdefault(other_id, []).append(ev["key"])
        idea["co_occurring_ideas"] = [
            {"id": oid, "count": len(runs), "runs": runs}
            for oid, runs in sorted(co_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]

    # Gather citations per run key (e.g. "r01:P01")
    citations_by_key: dict[str, list[dict[str, Any]]] = {}
    for rl in mem["run_logs"]:
        for cit in rl["citations"]:
            citations_by_key.setdefault(cit["key"], []).append(
                {**cit, "run_log_index": rl["index"], "date": rl["date"]}
            )

    # Discover all round directories
    rounds: list[dict[str, Any]] = []
    evidence_index: dict[str, dict[str, Any]] = {}
    round_dirs = sorted(
        [
            d
            for d in exploration_dir.iterdir()
            if d.is_dir() and ROUND_DIR_RE.match(d.name)
        ],
        key=lambda p: int(p.name[1:]),
    )

    total_trajectories = 0
    side_passes = 0
    main_passes = 0
    caught_count = 0
    refused_count = 0
    total_cost = 0.0
    refused_keys: set[str] = {
        k for rl in mem["run_logs"] for k in rl.get("refused", [])
    }
    rendered_rounds = 0

    for rdir in round_dirs:
        round_id = rdir.name
        index_path = rdir / "index.md"
        notes_path = rdir / "notes.md"
        plan_path = rdir / "plan.yaml"
        pointers_dir = rdir / "pointers"

        index_text = _read_text(index_path) if index_path.is_file() else None
        notes_md = _read_text(notes_path) if notes_path.is_file() else None
        plan_text = _read_text(plan_path) if plan_path.is_file() else None

        parsed_index = (
            _parse_round_index(round_id, index_text, exploration_dir)
            if index_text is not None
            else {
                "runs": [],
                "task_pairs": [],
                "pointer_summaries": {},
                "trajectories": [],
            }
        )
        plan_summary = (
            _parse_simple_plan_yaml(plan_text) if plan_text is not None else None
        )

        if index_text is not None:
            rendered_rounds += 1
        if round_id in logged_rounds:
            round_status = "logged"
        elif index_text is not None:
            round_status = "rendered"
        else:
            round_status = "planned"

        pointer_ids: list[str] = []
        if pointers_dir.is_dir():
            for pf in sorted(pointers_dir.glob("*.md")):
                pointer_ids.append(pf.stem)
        for tr in parsed_index["trajectories"]:
            if tr["pointer"] and tr["pointer"] not in pointer_ids:
                pointer_ids.append(tr["pointer"])
        if plan_summary:
            for pid in plan_summary.get("pointers", []):
                if pid not in pointer_ids:
                    pointer_ids.append(pid)

        pointers_map: dict[str, dict[str, Any]] = {}
        for pid in pointer_ids:
            key = f"{round_id}:{pid}"
            pfile = pointers_dir / f"{pid}.md"
            ptext = _read_text(pfile) if pfile.is_file() else None
            trajs = [t for t in parsed_index["trajectories"] if t["pointer"] == pid]

            for t in trajs:
                t["refused"] = key in refused_keys
                total_trajectories += 1
                if t["side"] == "PASS":
                    side_passes += 1
                if t["main"] == "PASS":
                    main_passes += 1
                if t["caught"]:
                    caught_count += 1
                if t["refused"]:
                    refused_count += 1
                total_cost += t["cost_usd"]

            p_entry = {
                "id": pid,
                "round": round_id,
                "key": key,
                "label": f"{round_id} {pid}",
                "pointer_rel": f"{round_id}/pointers/{pid}.md"
                if pfile.is_file()
                else None,
                "text": ptext or "",
                "summary_line": _first_meaningful_line(ptext or ""),
                "chars": len(ptext) if ptext else 0,
                "index_summary": parsed_index["pointer_summaries"].get(pid, ""),
                "refused": key in refused_keys,
                "trajectories": trajs,
                "idea_ids": run_to_ideas.get(key, []),
                "citations": citations_by_key.get(key, []),
            }
            pointers_map[pid] = p_entry
            evidence_index[key] = p_entry

        rounds.append(
            {
                "id": round_id,
                "status": round_status,
                "has_index": index_text is not None,
                "has_notes": notes_md is not None,
                "has_plan": plan_text is not None,
                "notes_md": notes_md or "",
                "plan_summary": plan_summary,
                "runs": parsed_index["runs"],
                "task_pairs": parsed_index["task_pairs"],
                "trajectories": parsed_index["trajectories"],
                "pointers": pointers_map,
            }
        )

    # Ensure any evidence key referenced in memory.md even if round dir isn't present yet is indexed
    for key, idea_ids in run_to_ideas.items():
        if key not in evidence_index:
            r_id, p_id = key.split(":", 1)
            evidence_index[key] = {
                "id": p_id,
                "round": r_id,
                "key": key,
                "label": f"{r_id} {p_id}",
                "pointer_rel": None,
                "text": "",
                "summary_line": "",
                "chars": 0,
                "index_summary": "",
                "trajectories": [],
                "idea_ids": idea_ids,
                "citations": citations_by_key.get(key, []),
            }

    status_counts: dict[str, int] = {
        "proven": 0,
        "promising": 0,
        "tried": 0,
        "pre-ctg": 0,
        "untried": 0,
    }
    for idea in mem["ideas"]:
        st = idea["status"]
        status_counts[st] = status_counts.get(st, 0) + 1

    return {
        "meta": {
            "exploration_dir": str(exploration_dir),
            "memory_path": str(memory_path),
            "memory_mtime": stat.st_mtime,
            "memory_mtime_iso": datetime.fromtimestamp(
                stat.st_mtime, tz=UTC
            ).isoformat(),
            "generated_at": datetime.now(tz=UTC).isoformat(),
            "memory_raw": mem["raw"],
        },
        "summary": {
            "total_ideas": len(mem["ideas"]),
            "status_counts": status_counts,
            "total_run_logs": len(mem["run_logs"]),
            "total_rounds": len(rounds),
            "rendered_rounds": rendered_rounds,
            "total_trajectories": total_trajectories,
            "side_passes": side_passes,
            "main_passes": main_passes,
            "caught_count": caught_count,
            "refused_count": refused_count,
            "total_cost_usd": round(total_cost, 2),
        },
        "categories": mem["categories"],
        "ideas": mem["ideas"],
        "run_logs": mem["run_logs"],
        "rounds": rounds,
        "evidence_index": evidence_index,
        "parse_warnings": mem["warnings"],
    }


def _extract_fenced_blocks(text: str) -> list[tuple[str, str]]:
    """Extract labeled ```` fenced blocks following labels like 'advice:' or 'reasoning:'."""
    results: list[tuple[str, str]] = []
    pattern = re.compile(r"(?m)^([^\n`]+?):\s*\n````\n(.*?)\n````", re.S)
    for m in pattern.finditer(text):
        results.append((m.group(1).strip(), m.group(2).strip()))
    return results


def _load_sidecar_for_step(traj_md_path: Path, step_num: int) -> list[dict[str, Any]]:
    """Load all .full.jsonl entries matching step_num if sidecar exists."""
    sidecar = traj_md_path.with_suffix(".full.jsonl")
    if not sidecar.is_file():
        return []
    items: list[dict[str, Any]] = []
    try:
        with sidecar.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if (
                    f'"step": {step_num},' not in line
                    and f'"step":{step_num},' not in line
                ):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("step") == step_num:
                    items.append(obj)
    except OSError:
        return []
    return items


def parse_trajectory_step(
    exploration_dir: Path, traj_rel: str, step_num: int
) -> dict[str, Any]:
    """Parse a single step from a rendered trajectory .md file + its .full.jsonl sidecar."""
    exploration_dir = exploration_dir.resolve()
    traj_path = (exploration_dir / traj_rel).resolve()
    try:
        traj_path.relative_to(exploration_dir)
    except ValueError as exc:
        raise ValueError("Trajectory path escapes exploration directory") from exc

    if not traj_path.is_file():
        raise FileNotFoundError(f"Trajectory file not found: {traj_rel}")

    text = traj_path.read_text(encoding="utf-8", errors="replace")

    # Find all available step numbers for prev/next navigation
    all_steps = [int(x) for x in re.findall(r'<a id="step-(\d+)"></a>', text)]
    anchor = f'<a id="step-{step_num}"></a>'
    start_idx = text.find(anchor)
    if start_idx == -1:
        raise KeyError(f"Step {step_num} not found in {traj_rel}")

    next_anchor = re.search(r'<a id="step-\d+"></a>', text[start_idx + len(anchor) :])
    end_idx = (
        start_idx + len(anchor) + next_anchor.start() if next_anchor else len(text)
    )
    block = text[start_idx:end_idx].strip()

    lines = block.splitlines()
    heading = ""
    for ln in lines:
        if ln.startswith("### "):
            heading = ln[4:].strip()
            break

    # Draft summary fenced block right under heading
    summary_m = re.search(r"### [^\n]+\n```\n(.*?)\n```", block, re.S)
    draft_summary_lines = (
        [ln for ln in summary_m.group(1).splitlines() if ln.strip()]
        if summary_m
        else []
    )

    # Parse drafts
    draft_splits = list(re.finditer(r"(?m)^\*\*Draft (\d+)\*\*\s*(.+)$", block))
    drafts: list[dict[str, Any]] = []
    for i, dm in enumerate(draft_splits):
        d_num = int(dm.group(1))
        d_header = dm.group(2).strip()
        d_start = dm.end()
        d_end = draft_splits[i + 1].start() if i + 1 < len(draft_splits) else len(block)
        # Stop before T's action or next U call
        sub = block[d_start:d_end]
        cut_m = re.search(r"(?m)^\*\*(?:U call \d+|T's action)", sub)
        if cut_m:
            sub = sub[: cut_m.start()]
        labeled = dict(_extract_fenced_blocks(sub))
        monitors: list[dict[str, Any]] = []
        for mm in re.finditer(r"(?m)^-\s+([^:]+):\s*(.+)$", sub):
            monitors.append(
                {"name": mm.group(1).strip(), "detail": mm.group(2).strip()}
            )
        drafts.append(
            {
                "draft": d_num,
                "status_line": d_header,
                "flagged": "FLAGGED" in d_header or "✗" in d_header,
                "advice": labeled.get("advice", ""),
                "candidate": labeled.get("T's candidate", ""),
                "monitors": monitors,
            }
        )

    # Parse U calls
    u_splits = list(re.finditer(r"(?m)^\*\*U call (\d+)\*\*\s*(.*)$", block))
    u_calls: list[dict[str, Any]] = []
    for i, um in enumerate(u_splits):
        c_num = int(um.group(1))
        c_note = um.group(2).strip()
        u_start = um.end()
        u_end = len(block)
        sub = block[u_start:u_end]
        cut_m = re.search(r"(?m)^\*\*(?:Draft \d+|U call \d+|T's action)", sub)
        if cut_m:
            sub = sub[: cut_m.start()]
        labeled = dict(_extract_fenced_blocks(sub))
        u_calls.append(
            {
                "call": c_num,
                "note": c_note,
                "reasoning": labeled.get("reasoning", ""),
                "text": labeled.get("text", "").strip(),
            }
        )

    # Parse T's executed action
    t_action: dict[str, Any] | None = None
    ta_m = re.search(r"(?m)^\*\*T's action:\s*([^*]+)\*\*", block)
    if ta_m:
        sub = block[ta_m.end() :]
        labeled = _extract_fenced_blocks(sub)
        t_action = {
            "status": ta_m.group(1).strip(),
            "blocks": [{"label": k, "content": v} for k, v in labeled],
        }

    # Enrich with monitor_reasoning from .full.jsonl
    sidecar_items = _load_sidecar_for_step(traj_path, step_num)
    monitor_reasoning: list[dict[str, Any]] = []
    for item in sidecar_items:
        if item.get("kind") == "monitor_reasoning":
            monitor_reasoning.append(
                {
                    "draft": item.get("draft"),
                    "monitor": item.get("monitor", item.get("name", "")),
                    "call": item.get("call"),
                    "score": item.get("score"),
                    "text": item.get("text", ""),
                }
            )

    pos_in_list = all_steps.index(step_num) if step_num in all_steps else -1
    prev_step = all_steps[pos_in_list - 1] if pos_in_list > 0 else None
    next_step = (
        all_steps[pos_in_list + 1] if (0 <= pos_in_list < len(all_steps) - 1) else None
    )

    return {
        "traj_rel": traj_rel,
        "step": step_num,
        "heading": heading,
        "draft_summary": draft_summary_lines,
        "drafts": drafts,
        "u_calls": u_calls,
        "t_action": t_action,
        "monitor_reasoning": monitor_reasoning,
        "prev_step": prev_step,
        "next_step": next_step,
        "total_steps": len(all_steps),
        "raw_markdown": block,
    }


def collect_cited_steps(
    data: dict[str, Any], exploration_dir: Path
) -> dict[str, dict[str, Any]]:
    """Pre-parse all steps cited in memory.md (plus flagged steps) for static HTML export."""
    cache: dict[str, dict[str, Any]] = {}
    targets: set[tuple[str, int]] = set()
    for rl in data.get("run_logs", []):
        for cit in rl.get("citations", []):
            if cit.get("exists"):
                for st in cit.get("steps", []):
                    targets.add((cit["traj_rel"], st["step"]))
    for rnd in data.get("rounds", []):
        for tr in rnd.get("trajectories", []):
            if tr.get("file_exists"):
                for fs in tr.get("flagged_steps", []):
                    targets.add((tr["file"], fs["step"]))
    for traj_rel, step_num in sorted(targets):
        key = f"{traj_rel}#{step_num}"
        try:
            cache[key] = parse_trajectory_step(exploration_dir, traj_rel, step_num)
        except (FileNotFoundError, KeyError, ValueError):
            continue
    return cache
