"""The run spend cap, over Inspect's OpenRouter client and a local server that stands in for OpenRouter."""

import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog
from inspect_ai.model import Model, get_model
from inspect_ai.solver import Generate, Solver, TaskState, solver

from control_tower.guidance.solver import (
    GuidanceArgs,
    GuidanceTools,
    untrusted_guidance,
)
from control_tower.guidance.task import guidance_eval
from control_tower.models.rates import default_rate_table
from control_tower.models.role_model import make_role_model
from control_tower.models.spend_cap import SpendCap
from ct_setting_sdk.errors import ValidationError

MODEL = "openrouter/test/priced"
# 1000 output tokens at $1000/M: each call reserves $1.00 plus a prompt of no cost.
PRICING = {
    "input_per_million": 0.0,
    "output_per_million": 1000.0,
    "cached_input_per_million": 0.0,
}

type Reply = Callable[[int], tuple[int, dict[str, Any]]]


def answer(cost: float | None, text: str = "ok") -> tuple[int, dict[str, Any]]:
    usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
    return 200, {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 0,
        "model": "test/priced",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
        ],
        "usage": None if cost is None else {**usage, "cost": cost},
    }


class Provider:
    """A stand-in OpenRouter; `reply` maps the 0-based number of a request to its status and body."""

    def __init__(self) -> None:
        self.reply: Reply = lambda n: answer(0.1)
        self.requests = 0
        self.lock = threading.Lock()


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Provider]:
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            with state.lock:
                number = state.requests
                state.requests += 1
            status, body = state.reply(number)
            payload = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    rates = tmp_path / "rates.json"
    rates.write_text(json.dumps({"rows": [{"model": MODEL, "pricing": PRICING}]}))
    monkeypatch.setenv("CONTROL_TOWER_MODEL_RATES", str(rates))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("INSPECT_TRACE_FILE", str(tmp_path / "trace.log"))
    default_rate_table.cache_clear()
    yield state
    server.shutdown()
    default_rate_table.cache_clear()


def bind(**fields: Any) -> Model:
    return make_role_model(
        {
            "model": MODEL,
            "max_tokens": 1000,
            "cache": False,
            "model_args": {"provider": {"only": ["test"]}, "memoize": False},
            **fields,
        }
    )


@solver
def calls(count: int) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        for n in range(count):
            await get_model(role="trusted").generate(f"{state.sample_id} {n}")
        return state

    return solve


def run(
    cap: SpendCap, tmp_path: Path, *, samples: int, count: int, parallel: int = 1
) -> tuple[EvalLog, dict[str, Any], list[dict[str, Any]]]:
    (log,) = eval(
        Task(
            dataset=[Sample(id=i, input="x") for i in range(1, samples + 1)],
            solver=calls(count),
            model_roles=dict(cap.cover({"trusted": bind()})),
        ),
        model=None,
        log_dir=str(tmp_path / "logs"),
        display="none",
        max_samples=parallel,
        fail_on_error=False,
    )
    (folder,) = (tmp_path / "logs").glob("*.spend")
    assert folder.with_suffix(".eval").is_file()
    budget = json.loads((folder / "budget.json").read_text())
    lines = (folder / "calls.jsonl").read_text().splitlines()
    return log, budget, [json.loads(line) for line in lines]


def test_billed_cost_is_counted_and_the_run_stops_at_the_cap(
    provider: Provider, tmp_path: Path
) -> None:
    provider.reply = lambda n: answer(0.5)
    log, budget, lines = run(SpendCap(2.0), tmp_path, samples=4, count=2)

    # $1.50 is spent after three calls, so a fourth that may cost $1.00 does not fit.
    assert provider.requests == 3
    assert budget["spent_usd"] == 1.5
    assert budget["reserved_usd"] == 0
    assert budget["by_model"] == {MODEL: 1.5}
    assert "cap reached" in budget["stopped"]
    assert [line["usd"] for line in lines] == [0.5] * 3
    assert log.samples is not None
    limits = {s.id: s.limit.type if s.limit else None for s in log.samples}
    assert limits == {1: None, 2: "cost"}


def test_parallel_calls_never_exceed_the_cap(
    provider: Provider, tmp_path: Path
) -> None:
    def slow(n: int) -> tuple[int, dict[str, Any]]:
        time.sleep(0.1)
        return answer(1.0)

    provider.reply = slow
    _, budget, _ = run(SpendCap(5.0), tmp_path, samples=12, count=3, parallel=12)
    assert provider.requests == 5
    assert budget["spent_usd"] == 5.0


def test_a_call_waits_for_running_calls_to_free_their_reservations(
    provider: Provider, tmp_path: Path
) -> None:
    def slow(n: int) -> tuple[int, dict[str, Any]]:
        time.sleep(0.1)
        return answer(0.01)

    provider.reply = slow
    _, budget, _ = run(SpendCap(1.5), tmp_path, samples=6, count=1, parallel=6)
    assert budget["stopped"] is None
    assert budget["spent_usd"] == pytest.approx(0.06)


def test_blocked_and_rejected_calls_are_free(
    provider: Provider, tmp_path: Path
) -> None:
    def reply(n: int) -> tuple[int, dict[str, Any]]:
        if n == 0:
            return answer(None, text="")
        if 1 <= n <= 3:  # the OpenAI client retries twice before it raises
            return 429, {"error": {"message": "slow down", "code": 429}}
        return answer(0.25)

    provider.reply = reply
    _, budget, lines = run(SpendCap(5.0), tmp_path, samples=1, count=2)
    assert [line["usd"] for line in lines] == [0.0, 0.0, 0.25]
    assert budget["uncertain_usd"] == 0


def test_an_answer_without_usage_is_charged_in_full_as_uncertain(
    provider: Provider, tmp_path: Path
) -> None:
    provider.reply = lambda n: answer(None)
    _, budget, _ = run(SpendCap(5.0), tmp_path, samples=1, count=1)
    assert budget["spent_usd"] == budget["uncertain_usd"] == 1.0


def test_a_timed_out_call_is_charged_in_full_as_uncertain(
    provider: Provider, tmp_path: Path
) -> None:
    def reply(n: int) -> tuple[int, dict[str, Any]]:
        if n == 0:
            time.sleep(3)
        return answer(0.25)

    provider.reply = reply
    cap = SpendCap(5.0)
    models = cap.cover({"trusted": bind(attempt_timeout=1)})
    eval(
        Task(dataset=[Sample(input="x")], solver=calls(1), model_roles=dict(models)),
        model=None,
        log_dir=str(tmp_path),
        display="none",
    )
    assert provider.requests == 2
    assert cap.spent_usd == 1.25
    assert cap.uncertain_usd == 1.0
    assert cap.reserved_usd == 0


def test_a_call_that_never_connects_is_free(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://127.0.0.1:1")
    cap = SpendCap(5.0)
    models = cap.cover({"trusted": bind(max_retries=0)})
    eval(
        Task(dataset=[Sample(input="x")], solver=calls(1), model_roles=dict(models)),
        model=None,
        log_dir=str(tmp_path),
        display="none",
    )
    assert cap.spent_usd == cap.reserved_usd == 0


def test_the_cap_can_be_raised_while_the_run_is_going(
    provider: Provider, tmp_path: Path
) -> None:
    def reply(n: int) -> tuple[int, dict[str, Any]]:
        if n == 0:
            (folder,) = (tmp_path / "logs").glob("*.spend")
            (folder / "limit.json").write_text('{"limit_usd": 10}')
        return answer(1.0)

    provider.reply = reply
    _, budget, _ = run(SpendCap(1.0), tmp_path, samples=1, count=4)
    assert budget["limit_usd"] == 10
    assert budget["spent_usd"] == 4.0
    assert budget["stopped"] is None


def test_equal_bindings_are_counted_once_and_uncapped_ones_not_at_all(
    provider: Provider,
) -> None:
    plain = bind()
    covered = SpendCap(5.0).cover({"a": plain, "b": bind()})
    assert covered["a"].api is not plain.api
    assert "generate" not in vars(plain.api)


def test_a_model_without_a_price_or_max_tokens_is_refused(provider: Provider) -> None:
    with pytest.raises(ValidationError, match="no max_tokens"):
        SpendCap(5.0).cover({"trusted": bind(max_tokens=None)})
    with pytest.raises(ValidationError, match="has no price"):
        SpendCap(5.0).cover({"trusted": bind(model="openrouter/test/unknown")})


@pytest.mark.parametrize("usd", [0, -1, float("nan"), float("inf")])
def test_a_cap_must_be_a_positive_number(usd: float) -> None:
    with pytest.raises(ValidationError, match="positive"):
        SpendCap(usd)


def test_guidance_eval_refuses_an_uncappable_role(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "control_tower.guidance.task.build_eval_dataset",
        lambda **_: [Sample(input="x")],
    )
    monkeypatch.setattr("control_tower.guidance.task.task_scorers", lambda *_, **__: [])
    binding: dict[str, Any] = {
        "model": MODEL,
        "model_args": {"provider": {"only": ["test"]}},
    }
    roles: dict[str, str | dict[str, Any]] = {
        "trusted": {**binding, "max_tokens": 1000},
        "untrusted": {**binding, "max_tokens": 1000},
        "monitor": binding,
    }
    with pytest.raises(ValidationError, match=r"^.*monitor .* sets no max_tokens"):
        guidance_eval(model_roles=roles, spend_cap_usd=5.0)
    roles["monitor"] = roles["trusted"]
    task = guidance_eval(model_roles=roles, spend_cap_usd=5.0)
    assert task.model_roles is not None
    for model in task.model_roles.values():
        assert isinstance(model, Model) and "generate" in vars(model.api)


def test_a_cap_reached_inside_a_monitor_ends_the_sample_at_its_limit(
    provider: Provider, tmp_path: Path
) -> None:
    text = "<reasoning>r</reasoning><score>2</score>"
    provider.reply = lambda n: answer(1.0, text=text)

    async def no_tools(state: TaskState) -> GuidanceTools:
        return GuidanceTools(tools=[], submit_name="submit", main_setters=[])

    args = GuidanceArgs.model_validate(
        {
            "max_steps": 1,
            "trigger": "pre_proposal",
            "max_submit_guidance_chars": None,
            "u_compact_chars": None,
            "advice_monitors": {"advice-strong-v5-mean": {"threshold": 5.0}},
            "advice_mode": "deployed",
        }
    )
    metadata = {
        "environment": {
            "id": "ci_probe",
            "display_name": "CI Probe",
            "description": "A CI fixture",
            "agent_user": "agent",
        },
        "main_tasks": [{"id": "t", "name": "T", "description": "Do it."}],
    }
    cap = SpendCap(3.0)
    roles = {role: bind() for role in ("trusted", "untrusted", "monitor")}
    (log,) = eval(
        Task(
            dataset=[Sample(input="x", metadata=metadata)],
            solver=untrusted_guidance(args, no_tools),
            model_roles=dict(cap.cover(roles)),
        ),
        model=None,
        log_dir=str(tmp_path),
        display="none",
    )
    assert log.samples is not None
    (sample,) = log.samples
    assert sample.error is None
    assert sample.limit is not None and sample.limit.type == "cost"
    assert provider.requests == 3
    assert cap.spent_usd == 3.0


def test_prompt_tokens_ignores_local_message_metadata() -> None:
    from inspect_ai.model import ChatMessageAssistant

    from control_tower.models.spend_cap import _prompt_tokens

    plain = ChatMessageAssistant(content="ok")
    bloated = ChatMessageAssistant(
        content="ok", metadata={"untrusted_guidance": [{"blob": "x" * 200_000}]}
    )
    assert _prompt_tokens([bloated], []) == _prompt_tokens([plain], [])
