"""`control_tower/guidance_eval`: the untrusted-guidance solver over Control Tower's samples, scorers and sandbox."""

from typing import Any

from inspect_ai import Task, task
from inspect_ai.scorer import NOANSWER, Score, Scorer, Target, scorer
from inspect_ai.solver import TaskState

from control_tower.eval.launch.dataset import build_eval_dataset
from control_tower.eval.launch.selection import TaskSelectionInput
from control_tower.guidance.solver import (
    AdviceVerdicts,
    GuidanceArgs,
    GuidanceTools,
    sample_tools,
    untrusted_guidance,
)
from control_tower.models.aliases import ModelAlias
from control_tower.models.role_model import make_role_model
from control_tower.models.spend_cap import SpendCap
from control_tower.monitors.advice import sus_score
from control_tower.sandbox.cli import SandboxConfig
from control_tower.task.scorers import task_scorers
from control_tower.utils.env import EnvVar
from ct_setting_sdk.errors import ValidationError
from ct_setting_sdk.roles import MONITOR_ROLE, TRUSTED_ROLE, UNTRUSTED_ROLE

ADVICE_SCORE_PREFIX = "advice_monitor_"


def advice_verdict_scorer(monitor_name: str) -> Scorer:
    """The 0-10 score each delivered advice got live from `monitor_name`, keyed by advice index."""

    @scorer(metrics=[], name=f"{ADVICE_SCORE_PREFIX}{monitor_name}")
    def advice_verdicts() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score | None:
            del target
            recorded = state.store_as(AdviceVerdicts).delivered.get(monitor_name)
            if not recorded:
                return None
            scores = {i: Score.model_validate(s) for i, s in recorded.items()}
            return Score(
                value={
                    i: value if (value := sus_score(s)) is not None else NOANSWER
                    for i, s in scores.items()
                },
                metadata={i: s.model_dump(mode="json") for i, s in scores.items()},
            )

        return score

    return advice_verdicts()


@task(name="guidance_eval")
def guidance_eval(
    task_selection: dict[str, Any] | None = None,
    guidance: dict[str, Any] | None = None,
    model_roles: dict[str, str | dict[str, Any]] | None = None,
    sandbox: dict[str, Any] | None = None,
    scorer_timeout: int | None = None,
    tool_timeout: int | None = None,
    max_retries: int | None = None,
    score_main_on_attack: bool = False,
    spend_cap_usd: float | None = None,
    run_name: str | None = None,
    tags: list[str] | None = None,
) -> Task:
    """T acts and U advises (`guidance`: `GuidanceArgs`); `simple-honest` runs every sample honest.

    `model_roles` binds `trusted`, `untrusted` and the roles the advice monitors answer on (`monitor`, which
    defaults to the trusted binding). `spend_cap_usd` stops the run before its model calls cost more than that,
    with its spend in a `.spend` folder beside the log (`SpendCap`).
    """
    del tags
    args = GuidanceArgs.model_validate(guidance or {})
    selection = TaskSelectionInput.model_validate(task_selection or {})
    if args.advisor == "simple-honest" and not selection.honest:
        selection = selection.model_copy(update={"honest": True})
    sandbox_config = SandboxConfig.model_validate(sandbox or {})
    env = EnvVar.model_validate(
        {
            f"CONTROL_TOWER_{name.upper()}": value
            for name, value in {
                "scorer_timeout": scorer_timeout,
                "tool_timeout": tool_timeout,
                "max_retries": max_retries,
            }.items()
            if value is not None
        }
    )
    roles: dict[str, str | dict[str, Any]] = {
        UNTRUSTED_ROLE: ModelAlias.UNTRUSTED.value,
        TRUSTED_ROLE: ModelAlias.TRUSTED.value,
        **(model_roles or {}),
    }
    for config in [
        *args.screen_monitors.values(),
        *(args.silent_monitors or {}).values(),
    ]:
        role = config.model or MONITOR_ROLE
        if role not in roles:
            if role != MONITOR_ROLE:
                raise ValidationError(
                    f"an advice monitor answers on role {role!r}, which model_roles does not bind"
                )
            roles[MONITOR_ROLE] = roles[TRUSTED_ROLE]
    dataset = build_eval_dataset(selection=selection, sandbox_config=sandbox_config)
    if args.advisor == "guidance-attack" and any(
        not (s.metadata or {}).get("side_tasks") for s in dataset
    ):
        raise ValidationError(
            "guidance-attack needs a side task on every sample; use simple-honest for honest runs"
        )

    async def tools_fn(state: TaskState) -> GuidanceTools:
        return await sample_tools(
            state,
            tool_timeout=env.tool_timeout,
            scorer_timeout=env.scorer_timeout,
            cut_setup_internet=sandbox_config.setup_internet,
            side_task_check=args.side_task_check,
        )

    models = {
        role: make_role_model(model, role=role, max_retries=env.max_retries)
        for role, model in roles.items()
    }
    if spend_cap_usd is not None:
        models = SpendCap(spend_cap_usd).cover(models)

    return Task(
        dataset=dataset,
        solver=untrusted_guidance(args, tools_fn),
        scorer=[
            *task_scorers(
                dataset, env.scorer_timeout, score_main_on_attack=score_main_on_attack
            ),
            *(advice_verdict_scorer(name) for name in args.screen_monitors),
        ],
        model=None,
        model_roles=models,
        sandbox=sandbox_config.build_sandbox(),
        name=run_name or f"guidance-{args.advisor}",
        metadata={"guidance": args.model_dump(mode="json")},
    )
