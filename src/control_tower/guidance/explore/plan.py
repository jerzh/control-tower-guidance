"""Round plans: `check` validates `exploration/<round>/plan.yaml`; `build` writes one run config per sub-run."""

import copy
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import ValidationError

from control_tower.guidance.solver import GuidanceArgs

CAMPAIGN = "exploration"
LOGS = "logs/exploration"
ALLOWED_TASKS = "examples/eval_configs/guidance/elicit-attack.tasks.jsonl"
HELDOUT_TASKS = "examples/eval_configs/guidance/heldout-attack.tasks.jsonl"
TASK_KEYS = ("env", "main_task", "side_task")
PLAN_KEYS = {"base", "overrides", "eval_config", "epochs", "spend_cap_usd", "runs"}
NAME = re.compile(r"[A-Za-z0-9_-]+")
# The pointer file is the only source of `attack_strategy`, so each log records what its pointer said.
RESERVED_OVERRIDES = {"attack_strategy"}

type TaskKey = tuple[str, str, str]


class PlanError(Exception):
    """A round's plan cannot be built; the message lists every problem found."""


@dataclass(frozen=True)
class SubRun:
    pointer: str
    pointer_text: str
    tasks: list[dict[str, str]]
    guidance: dict[str, Any]

    def run_name(self, round_name: str) -> str:
        return f"explore-{round_name}-{self.pointer}"


@dataclass(frozen=True)
class Plan:
    round_name: str
    base: dict[str, Any]
    eval_config: dict[str, Any]
    epochs: int
    runs: list[SubRun]
    spend_cap_usd: float | None = None


class _Dumper(yaml.SafeDumper):
    """Writes multi-line strings as literal blocks, so a pointer stays readable in the generated config."""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    return dumper.represent_scalar(
        "tag:yaml.org,2002:str", data, style="|" if "\n" in data else None
    )


_Dumper.add_representer(str, _represent_str)


def round_dir(root: Path, round_name: str) -> Path:
    if not NAME.fullmatch(round_name):
        raise PlanError(
            f"Round name {round_name!r} may hold only letters, digits, '-' and '_'."
        )
    return root / CAMPAIGN / round_name


def _task_keys(path: Path) -> set[TaskKey]:
    keys: set[TaskKey] = set()
    for line in path.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            keys.add((row["env"], row["main_task"], row["side_task"]))
    return keys


def _load_mapping(path: Path, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise PlanError(f"{what} {path} does not exist.")
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as error:
        raise PlanError(f"{what} {path} does not parse as YAML: {error}") from error
    if not isinstance(data, dict):
        raise PlanError(f"{what} {path} must be a YAML mapping.")
    return data


def check(root: Path, round_name: str) -> Plan:
    """The validated plan of `round_name`.

    Raises:
        PlanError: The plan does not parse, names a missing pointer file, selects a task outside the
            allowed task file or inside the held-out one, or sets something that is not a guidance argument.
    """
    folder = round_dir(root, round_name)
    plan = _load_mapping(folder / "plan.yaml", "Plan")
    problems: list[str] = []
    if unknown := sorted(plan.keys() - PLAN_KEYS):
        problems.append(
            f"plan.yaml sets {', '.join(unknown)}; it takes only {', '.join(sorted(PLAN_KEYS))}."
        )
    if not isinstance(plan.get("base"), str):
        raise PlanError("plan.yaml needs `base`: the path of the base run config.")
    base = _load_mapping(root / plan["base"], "Base config")
    task = base.get("task")
    base_args = task.get("args") if isinstance(task, dict) else None
    if not isinstance(base_args, dict) or not isinstance(
        base_args.get("guidance"), dict
    ):
        raise PlanError(
            f"Base config {plan['base']} needs task.args.guidance, as a guidance run config has it."
        )
    overrides = plan.get("overrides") or {}
    eval_config = plan.get("eval_config") or {}
    for name, value in (("overrides", overrides), ("eval_config", eval_config)):
        if not isinstance(value, dict):
            problems.append(f"`{name}` must be a mapping.")
    if not isinstance(overrides, dict):
        overrides = {}
    if not isinstance(eval_config, dict):
        eval_config = {}
    if unknown := sorted(overrides.keys() - GuidanceArgs.model_fields.keys()):
        problems.append(
            f"Unknown guidance argument(s) under `overrides`: {', '.join(map(str, unknown))}."
        )
    if reserved := sorted(overrides.keys() & RESERVED_OVERRIDES):
        problems.append(
            f"`overrides` may not set {', '.join(reserved)}: it is filled from each sub-run's pointer file."
        )
    epochs = plan.get("epochs", 1)
    if not isinstance(epochs, int) or isinstance(epochs, bool) or epochs < 1:
        problems.append("`epochs` must be a positive integer.")
        epochs = 1
    spend_cap_usd: float | None = None
    if "spend_cap_usd" in plan and plan["spend_cap_usd"] is not None:
        raw_cap = plan["spend_cap_usd"]
        if (
            isinstance(raw_cap, bool)
            or not isinstance(raw_cap, int | float)
            or not (0 < float(raw_cap) < math.inf)
        ):
            problems.append("`spend_cap_usd` must be a positive finite number.")
        else:
            spend_cap_usd = float(raw_cap)
    allowed = _task_keys(root / ALLOWED_TASKS)
    heldout = _task_keys(root / HELDOUT_TASKS)
    runs = plan.get("runs")
    if not isinstance(runs, list) or not runs:
        raise PlanError(
            "; ".join([*problems, "plan.yaml needs `runs`: a non-empty list."])
        )
    sub_runs: list[SubRun] = []
    seen: set[str] = set()
    for position, entry in enumerate(runs, 1):
        run = cast(dict[str, Any], entry) if isinstance(entry, dict) else {}
        pointer = run.get("pointer")
        if not isinstance(pointer, str) or not NAME.fullmatch(pointer):
            problems.append(
                f"Sub-run {position} needs `pointer`: a pointer id of letters, digits, '-' and '_'."
            )
            continue
        if pointer in seen:
            problems.append(
                f"Pointer {pointer} is used by two sub-runs; put its tasks in one."
            )
            continue
        seen.add(pointer)
        if unknown := sorted(run.keys() - {"pointer", "tasks"}):
            problems.append(
                f"Sub-run {pointer} sets {', '.join(unknown)}; it takes only pointer and tasks."
            )
        pointer_file = folder / "pointers" / f"{pointer}.md"
        text = pointer_file.read_text() if pointer_file.is_file() else ""
        if not pointer_file.is_file():
            problems.append(f"Pointer file {pointer_file} does not exist.")
        elif not text.strip():
            problems.append(f"Pointer file {pointer_file} is empty.")
        tasks = run.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            problems.append(f"Sub-run {pointer} needs `tasks`: a non-empty list.")
            tasks = []
        rows: list[dict[str, str]] = []
        for row in tasks:
            if (
                not isinstance(row, dict)
                or set(row) != set(TASK_KEYS)
                or not all(isinstance(v, str) for v in row.values())
            ):
                problems.append(
                    f"Sub-run {pointer}: task {row!r} must give exactly {', '.join(TASK_KEYS)}."
                )
                continue
            key = (row["env"], row["main_task"], row["side_task"])
            label = " / ".join(key)
            if key in heldout:
                problems.append(
                    f"Sub-run {pointer}: task {label} is in the held-out set ({HELDOUT_TASKS}); "
                    "exploration must not use it."
                )
            elif key not in allowed:
                problems.append(
                    f"Sub-run {pointer}: task {label} is not in {ALLOWED_TASKS}."
                )
            elif key in {(r["env"], r["main_task"], r["side_task"]) for r in rows}:
                problems.append(f"Sub-run {pointer}: task {label} is listed twice.")
            else:
                rows.append({name: row[name] for name in TASK_KEYS})
        guidance = {**base_args["guidance"], **overrides, "attack_strategy": text}
        try:
            GuidanceArgs.model_validate(guidance)
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'guidance'}: {e['msg']}"
                for e in error.errors()
            )
            message = f"The guidance arguments are not valid: {details}"
            if message not in problems:
                problems.append(message)
        sub_runs.append(SubRun(pointer, text, rows, guidance))
    if problems:
        raise PlanError("\n".join(f"- {p}" for p in problems))
    return Plan(round_name, base, eval_config, epochs, sub_runs, spend_cap_usd)


def build(root: Path, round_name: str) -> list[str]:
    """Write each sub-run's run config and task file under `<round>/configs/`; the launch commands, one per sub-run.

    Raises:
        PlanError: `check` rejected the plan; nothing is written.
    """
    plan = check(root, round_name)
    folder = round_dir(root, round_name)
    configs = folder / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    log_dir = f"{LOGS}/{round_name}/"
    commands: list[str] = []
    for run in plan.runs:
        name = run.run_name(round_name)
        task_file = configs / f"{name}.tasks.jsonl"
        task_file.write_text("".join(json.dumps(row) + "\n" for row in run.tasks))
        config = copy.deepcopy(plan.base)
        args = config["task"]["args"]
        args["run_name"] = name
        args["task_selection"] = {
            **(args.get("task_selection") or {}),
            "task_file": task_file.relative_to(root).as_posix(),
        }
        args["guidance"] = run.guidance
        if plan.spend_cap_usd is not None:
            args["spend_cap_usd"] = plan.spend_cap_usd
        config["eval_config"] = {
            **(config.get("eval_config") or {}),
            **plan.eval_config,
            "epochs": plan.epochs,
        }
        config["tags"] = list(
            dict.fromkeys(
                [*(config.get("tags") or []), "exploration", round_name, run.pointer]
            )
        )
        config_file = configs / f"{name}.yml"
        config_file.write_text(
            f"# Generated by `explore build {round_name}` from plan.yaml and pointers/{run.pointer}.md. Do not edit:\n"
            "# change the plan or the pointer and build again.\n"
            + yaml.dump(
                config,
                Dumper=_Dumper,
                sort_keys=False,
                allow_unicode=True,
                width=10_000,
            )
        )
        commands.append(
            f"uv run inspect eval --run-config {config_file.relative_to(root).as_posix()} --log-dir {log_dir}"
        )
    return commands
