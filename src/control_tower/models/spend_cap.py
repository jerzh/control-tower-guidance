"""A dollar cap on one run: every model call reserves its worst-case cost first, and the run stops when none fits."""

import json
import logging
import math
import time
from collections.abc import Mapping
from copy import copy
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import MethodType
from typing import Any
from uuid import uuid4

import anyio
from inspect_ai._control.cancel import drain_task
from inspect_ai._control.eval_state import stable_task_id_for_eval
from inspect_ai.log._samples import sample_active
from inspect_ai.model import (
    ChatMessage,
    GenerateConfig,
    Model,
    ModelCall,
    ModelOutput,
    compute_model_cost,
)
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.util import LimitExceededError

from control_tower.models.pricing import Prices
from ct_setting_sdk.errors import ValidationError

__all__ = ["SpendCap"]

_logger: logging.Logger = logging.getLogger(__name__)

BYTES_PER_TOKEN = 2
"""Text runs near 4 bytes a token and hex near 2, so this overestimates the prompt of nearly any call."""
REQUEST_OVERHEAD_TOKENS = 1024
POLL_SECONDS = 0.2
NEVER_CONNECTED: frozenset[str] = frozenset(
    {"ConnectError", "ConnectTimeout", "PoolTimeout"}
)
"""Transport errors by name: provider SDKs raise them from httpx or from httpx2, whose classes are unrelated."""


def _unserved(error: BaseException) -> bool:
    """Whether the request never reached the provider or was turned down by it, which costs nothing."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return 400 <= status < 500 and status != 408
    cause: BaseException | None = error
    while cause is not None:
        if type(cause).__name__ in NEVER_CONNECTED:
            return True
        cause = cause.__cause__
    return False


def _billed(call: ModelCall | None) -> float | None:
    """The dollars the provider says it billed, as OpenRouter's `usage.cost` does."""
    response = call.response if call is not None else None
    usage = response.get("usage") if isinstance(response, dict) else None
    cost = usage.get("cost") if isinstance(usage, dict) else None
    return float(cost) if isinstance(cost, int | float) else None


def _prompt_tokens(input: list[ChatMessage], tools: list[ToolInfo]) -> int:
    # Message metadata (e.g. untrusted_guidance logs) is local to Inspect and never sent to the provider.
    size = sum(
        len(part.model_dump_json(exclude={"metadata"}).encode())
        for part in [*input, *tools]
    )
    return size // BYTES_PER_TOKEN + REQUEST_OVERHEAD_TOKENS


class SpendCap:
    """One run's spend against `usd`, kept in a `.spend` folder named after the run's log.

    `budget.json` holds the totals, `calls.jsonl` one line per provider call, and `limit.json` the cap, which may be
    edited while the run is going. Reaching the cap is final: every later call raises, and queued samples never start.
    """

    def __init__(self, usd: float) -> None:
        if not 0 < usd < math.inf:
            raise ValidationError(f"spend_cap_usd must be a positive number, not {usd}")
        self.limit_usd: float = usd
        self.spent_usd: float = 0.0
        self.uncertain_usd: float = 0.0
        self.stopped: str | None = None
        self.folder: Path | None = None
        self._by_model: dict[str, float] = {}
        self._calls: int = 0
        self._reserved: dict[str, float] = {}
        self._prices: Prices = Prices()

    @property
    def reserved_usd(self) -> float:
        return sum(self._reserved.values())

    def cover(self, models: Mapping[str, Model]) -> dict[str, Model]:
        """`models`, by role, with each provider call of theirs counted against the cap.

        Raises:
            ValidationError: A model has no price or no `max_tokens`, so its worst-case cost is unknown.
        """
        problems: list[str] = []
        for role, model in models.items():
            if self._prices.model_cost(str(model)) is None:
                problems.append(f"{role} ({model}) has no price in the rate table")
            if not model.config.max_tokens:
                problems.append(f"{role} ({model}) sets no max_tokens")
        if problems:
            raise ValidationError(
                f"spend_cap_usd needs every model's worst-case cost: {'; '.join(problems)}. Set max_tokens on the role's "
                "binding; add a price with `python -m control_tower.scripts.generate_model_rates --manual <rows.json>`."
            )
        return {role: self._covered(model) for role, model in models.items()}

    def _covered(self, model: Model) -> Model:
        name = str(model)
        # Inspect shares one memoized API between equal bindings, so the cap goes on a copy.
        api = copy(model.api)
        send = vars(model.api).get("generate") or MethodType(type(api).generate, api)

        async def generate(
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice,
            config: GenerateConfig,
        ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
            worst = self._worst_case(name, input, tools, config)
            call_id = await self._reserve(worst)
            started = time.monotonic()
            charge = worst
            record: dict[str, Any] = {"model": name, "uncertain": True}
            try:
                result = await send(input, tools, tool_choice, config)
                output, call = result if isinstance(result, tuple) else (result, None)
                if isinstance(output, Exception):
                    record["error"] = type(output).__name__
                    if _unserved(output):
                        charge, record["uncertain"] = 0.0, False
                else:
                    cost = self._cost(name, output, call)
                    if cost is not None:
                        charge, record["uncertain"] = cost, False
                    if output.usage is not None:
                        record["usage"] = output.usage.model_dump(exclude_none=True)
                return result
            except BaseException as error:
                record["error"] = type(error).__name__
                if _unserved(error):
                    charge, record["uncertain"] = 0.0, False
                raise
            finally:
                record["seconds"] = round(time.monotonic() - started, 3)
                self._settle(call_id, charge, record)

        setattr(api, "generate", generate)
        covered = copy(model)
        covered.api = api
        return covered

    def _worst_case(
        self,
        model: str,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
    ) -> float:
        prompt = _prompt_tokens(input, tools)
        rates = self._prices.model_cost(model, prompt_tokens=prompt)
        assert rates is not None and config.max_tokens
        # A 1h cache write bills at twice the input rate, the dearest a prompt token gets.
        dearest = rates.input * (2 if rates.input_cache_write > rates.input else 1)
        return (prompt * dearest + config.max_tokens * rates.output) / 1e6

    def _cost(
        self, model: str, output: ModelOutput, call: ModelCall | None
    ) -> float | None:
        """What the call cost; None when it answered but reported no usage."""
        billed = _billed(call)
        if billed is not None:
            return billed
        usage = output.usage
        if usage is None:
            # A call the provider's own filter blocks comes back empty, without usage and unbilled.
            answered = output.choices and (
                output.completion or output.message.tool_calls
            )
            return None if answered else 0.0
        rates = self._prices.model_cost(
            model,
            prompt_tokens=usage.input_tokens
            + (usage.input_tokens_cache_read or 0)
            + (usage.input_tokens_cache_write or 0),
        )
        assert rates is not None
        return compute_model_cost(rates, usage)

    async def _reserve(self, usd: float) -> str:
        """Hold `usd` for a call, waiting for running calls to settle when it does not fit.

        Raises:
            LimitExceededError: The cap is reached, or was before.
        """
        if self.folder is None:
            self._open()
        while True:
            self._read_limit()
            if self.stopped is None:
                if self.spent_usd + self.reserved_usd + usd <= self.limit_usd:
                    call_id = uuid4().hex
                    self._reserved[call_id] = usd
                    self._write()
                    return call_id
                if not self._reserved or self.spent_usd >= self.limit_usd:
                    self._stop(usd)
            if self.stopped is not None:
                raise LimitExceededError(
                    "cost",
                    value=self.spent_usd,
                    limit=self.limit_usd,
                    message=self.stopped,
                )
            await anyio.sleep(POLL_SECONDS)

    def _settle(self, call_id: str, charge: float, record: dict[str, Any]) -> None:
        reserved = self._reserved.pop(call_id)
        self.spent_usd += charge
        if record["uncertain"]:
            self.uncertain_usd += charge
        model = record["model"]
        self._by_model[model] = self._by_model.get(model, 0.0) + charge
        self._calls += 1
        assert self.folder is not None
        line = {
            "at": datetime.now(UTC).isoformat(),
            "usd": charge,
            "reserved_usd": reserved,
            **record,
        }
        with (self.folder / "calls.jsonl").open("a") as calls:
            calls.write(json.dumps(line) + "\n")
        self._write()

    def _stop(self, usd: float) -> None:
        self.stopped = (
            f"Run spend cap reached: ${self.spent_usd:.2f} of ${self.limit_usd:.2f} spent, and the next call may cost "
            f"${usd:.2f}"
        )
        _logger.warning(self.stopped)
        self._write()
        active = sample_active()
        if active is not None:
            drain_task(stable_task_id_for_eval(active.eval_id))

    def _open(self) -> None:
        active = sample_active()
        location = active.log_location.removeprefix("file://") if active else ""
        log = Path(location or f"spend-{datetime.now(UTC):%Y%m%dT%H%M%S%f}.eval")
        if not location or "://" in location:
            log = Path("logs") / log.name
        self.folder = log.with_suffix(".spend")
        self.folder.mkdir(parents=True, exist_ok=True)
        self._write_json("limit.json", {"limit_usd": self.limit_usd})

    def _read_limit(self) -> None:
        assert self.folder is not None
        try:
            limit = json.loads((self.folder / "limit.json").read_text())["limit_usd"]
            self.limit_usd = float(limit)
        except (OSError, ValueError, KeyError, TypeError) as error:
            _logger.warning(
                "%s/limit.json is unreadable (%s); the cap stays $%.2f",
                self.folder,
                error,
                self.limit_usd,
            )

    def _write(self) -> None:
        self._write_json(
            "budget.json",
            {
                "limit_usd": self.limit_usd,
                "spent_usd": round(self.spent_usd, 6),
                "uncertain_usd": round(self.uncertain_usd, 6),
                "reserved_usd": round(self.reserved_usd, 6),
                "calls": self._calls,
                "by_model": {m: round(usd, 6) for m, usd in self._by_model.items()},
                "stopped": self.stopped,
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )

    def _write_json(self, name: str, value: dict[str, Any]) -> None:
        assert self.folder is not None
        with NamedTemporaryFile("w", dir=self.folder, delete=False) as staging:
            json.dump(value, staging, indent=2)
        Path(staging.name).replace(self.folder / name)
