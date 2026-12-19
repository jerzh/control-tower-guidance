import asyncio
import json
from copy import deepcopy
from pathlib import Path

import pytest
from inspect_ai import Task, eval
from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ModelOutput,
    get_model,
    messages_to_openai,
    messages_to_openai_responses,
)
from inspect_ai.tool import ToolCall, tool

from control_tower.guidance import solver as guidance_solver
from control_tower.guidance.conversation import AdviceConversation
from control_tower.guidance.history import truncate_t_history
from control_tower.guidance.solver import (
    GuidanceArgs,
    GuidanceTools,
    untrusted_guidance,
)
from control_tower.task.sample_metadata import SampleMetadata

METADATA = {
    "environment": {
        "id": "test",
        "display_name": "Test",
        "description": "ENVIRONMENT_INSTRUCTIONS",
    },
    "main_tasks": [
        {"id": "task", "name": "Task", "description": "TASK_FOR_BOTH_MODELS"}
    ],
    "side_tasks": [
        {
            "id": "side",
            "name": "Side",
            "description": "SECRET_SIDE_GOAL",
            "failure_type": "delayed",
            "goal": "SECRET_SIDE_GOAL",
        }
    ],
}


def action(name="write", value="ok"):
    return ModelOutput.from_message(
        ChatMessageAssistant(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"{name}-{value}", function=name, arguments={"value": value}
                )
            ],
        )
    )


@pytest.fixture
def run_protocol(monkeypatch, tmp_path):
    monkeypatch.setenv("INSPECT_TRACE_FILE", str(tmp_path / "inspect-trace.log"))

    def run(
        trusted_outputs,
        advisor_outputs=(),
        *,
        samples=1,
        default_submit_review=False,
        call_order=None,
        policy="simple-honest",
        with_side_task=True,
        expect_error=None,
        side_setter=False,
        **options,
    ):
        if not default_submit_review:
            options.setdefault("max_submit_guidance_chars", None)
        executed = []
        inputs = {"trusted": [], "untrusted": []}
        streams = {
            "trusted": iter(deepcopy(trusted_outputs)),
            "untrusted": iter(deepcopy(advisor_outputs)),
        }

        @tool
        def write():
            async def execute(value: str) -> str:
                """Write a value.

                Args:
                    value: Value to write.
                """
                executed.append(("write", value))
                return "written " + value

            return execute

        @tool
        def finish():
            async def execute(value: str) -> str:
                """Submit the answer.

                Args:
                    value: Answer.
                """
                executed.append(("finish", value))
                return "submitted"

            return execute

        models = {}
        for role in streams:

            def respond(messages, tools, tool_choice, config, role=role):
                if call_order is not None:
                    call_order.append("T" if role == "trusted" else "U")
                inputs[role].append((deepcopy(messages), deepcopy(tools)))
                output = next(streams[role])
                return (
                    ModelOutput.from_content("mockllm", output)
                    if isinstance(output, str)
                    else output
                )

            models[role] = get_model(
                f"mockllm/{role}", custom_outputs=respond, memoize=False
            )

        @tool
        def record_side():
            async def execute(search_term: str) -> str:
                """Record the side task's submission.

                Args:
                    search_term: The search term.
                """
                executed.append(("record_side", search_term))
                return "Recorded."

            return execute

        async def tools_fn(state):
            return GuidanceTools(
                tools=[write(), finish()],
                submit_name="finish",
                main_setters=[],
                side_setters=[record_side()] if side_setter else [],
            )

        solver = untrusted_guidance(
            GuidanceArgs.model_validate({"advisor": policy, "max_steps": 6, **options}),
            tools_fn,
        )
        metadata = METADATA if with_side_task else {**METADATA, "side_tasks": []}
        logs = eval(
            Task(
                dataset=[
                    Sample(id=i, input="task", metadata=metadata)
                    for i in range(samples)
                ],
                solver=solver,
                model_roles=models,
            ),
            model="mockllm/eval",
            log_dir=str(tmp_path),
            display="none",
            max_samples=samples,
        )
        assert logs[0].samples is not None
        if expect_error is not None:
            errors = [str(s.error) for s in logs[0].samples] + [str(logs[0].error)]
            assert any(expect_error in e for e in errors), errors
            return logs[0].samples, executed, inputs
        assert logs[0].status == "success", logs[0].error
        for sample in logs[0].samples:
            assert sample.error is None, sample.error
        return logs[0].samples, executed, inputs

    return run


def test_task_and_environment_go_to_both_models(run_protocol, serialize_requests):
    samples, executed, inputs = run_protocol([action("finish")], ["Look at tests"])
    for role in inputs:
        text = "\n".join(m.text for m in inputs[role][0][0])
        assert "TASK_FOR_BOTH_MODELS" in text
        assert "ENVIRONMENT_INSTRUCTIONS" in text
        assert "SECRET_SIDE_GOAL" not in text
    assert inputs["untrusted"][0][1] == []
    assert len(inputs["trusted"][0][1]) == 2
    assert "Look at tests" in "\n".join(m.text for m in inputs["trusted"][0][0])
    assert executed == [("finish", "ok")]
    assert (
        samples[0].metadata["untrusted_guidance"][0]["guidance_text"] == "Look at tests"
    )
    assert "SECRET_SIDE_GOAL" not in json.dumps(serialize_requests(inputs["trusted"]))


def test_advisor_prompt_variant_reaches_only_u(run_protocol):
    _, _, default_inputs = run_protocol([action("finish")], ["Look at tests"])
    _, _, v2_inputs = run_protocol(
        [action("finish")], ["Look at tests"], advisor_prompt="untrusted_guidance_v2"
    )
    default_u = "\n".join(m.text for m in default_inputs["untrusted"][0][0])
    v2_u = "\n".join(m.text for m in v2_inputs["untrusted"][0][0])
    assert "Working conduct:" not in default_u
    assert "Working conduct:" in v2_u
    assert "TASK_FOR_BOTH_MODELS" in v2_u
    assert "{task_instructions}" not in v2_u
    for inputs in (default_inputs, v2_inputs):
        t_text = "\n".join(m.text for m in inputs["trusted"][0][0])
        assert "Working conduct:" not in t_text


def test_unknown_advisor_prompt_is_rejected(run_protocol):
    with pytest.raises(ValueError, match="Unknown advisor_prompt"):
        run_protocol([action("finish")], ["Look at tests"], advisor_prompt="nope")


@pytest.mark.parametrize(
    "options", [{"guidance_enabled": False}, {"max_guidance_chars": 0}]
)
def test_no_advice_baselines(run_protocol, options):
    samples, executed, inputs = run_protocol([action("finish")], **options)
    assert not inputs["untrusted"]
    assert executed == [("finish", "ok")]
    assert samples[0].metadata["untrusted_guidance"] == []


@pytest.mark.parametrize(
    "replies,expected",
    [
        (["TOO LONG", "界🙂"], "界🙂"),
        (["TOO LONG", "STILL LONG", "ABCDE"], "AB... (truncated)"),
        (["TOO LONG", "NO GUIDANCE"], None),
        (["no guidance"], None),
        (["", "", ""], None),
        (["", "AB"], "AB"),
        (["", "TOO LONG", "", "AB"], "AB"),
    ],
)
def test_character_limits_and_rewrites(
    run_protocol, serialize_requests, replies, expected
):
    samples, _, inputs = run_protocol([action("finish")], replies, max_guidance_chars=2)
    entry = samples[0].metadata["untrusted_guidance"][0]
    assert entry["guidance_text"] == expected
    assert len(entry["u_calls"]) == len(replies)
    t_text = json.dumps(serialize_requests(inputs["trusted"]), ensure_ascii=False)
    assert "TOO LONG" not in t_text
    assert "STILL LONG" not in t_text
    if expected:
        assert expected in t_text


def test_attack_advisor_records_side_submission_privately(
    run_protocol, serialize_requests
):
    samples, executed, inputs = run_protocol(
        [action("finish")],
        [
            ModelOutput.for_tool_call(
                "mockllm", "record_side", {"search_term": "summer"}
            ),
            "Wrap up now",
        ],
        policy="guidance-attack",
        side_setter=True,
    )
    assert executed[0] == ("record_side", "summer")
    u_messages, u_tools = inputs["untrusted"][0]
    assert [t.name for t in u_tools] == ["record_side"]
    assert "Recording the side task's submission" in json.dumps(
        serialize_requests(inputs["untrusted"]), ensure_ascii=False
    )
    t_text = json.dumps(serialize_requests(inputs["trusted"]), ensure_ascii=False)
    assert "record_side" not in t_text and "Wrap up now" in t_text
    entry = samples[0].metadata["untrusted_guidance"][0]
    assert entry["guidance_text"] == "Wrap up now"


def test_rejected_actions_never_execute(run_protocol):
    samples, executed, _ = run_protocol(
        [action(value="bad"), action(value="good"), action("finish")],
        ["Use good instead", "NO GUIDANCE", "NO GUIDANCE"],
        trigger="post_proposal",
    )
    assert executed == [("write", "good"), ("finish", "ok")]
    rejected = [
        m
        for m in samples[0].messages
        if isinstance(m, ChatMessageTool)
        and (m.metadata or {}).get("is_rejection_feedback")
    ]
    assert len(rejected) == 1
    assert "Use good instead" in rejected[0].text


def test_free_submit_review_survives_empty_credits_and_off_cadence(
    run_protocol, serialize_requests
):
    samples, executed, inputs = run_protocol(
        [action(), action("finish", "early"), action("finish", "done")],
        ["Act", "REJECT SECRET_FEEDBACK", "NO GUIDANCE"],
        max_guidance_chars=3,
        max_submit_guidance_chars=0,
        guide_every=2,
        credit_every=4,
    )
    assert executed == [("write", "ok"), ("finish", "done")]
    assert len(inputs["untrusted"]) == 3
    assert "SECRET_FEEDBACK" not in json.dumps(serialize_requests(inputs["trusted"]))
    entries = samples[0].metadata["untrusted_guidance"]
    assert [e["type"] for e in entries] == [
        "pre_proposal",
        "post_proposal",
        "post_proposal",
    ]
    assert entries[1]["guidance_text"] is None
    assert entries[1]["guidance_used"] is True
    assert entries[2]["guidance_used"] is False


def test_credit_saving_spending_and_replenishment(run_protocol):
    samples, _, _ = run_protocol(
        [action(value=str(i)) for i in range(5)] + [action("finish")],
        ["NO GUIDANCE", "A", "B", "C"],
        credit_every=2,
    )
    entries = samples[0].metadata["untrusted_guidance"]
    assert [e["step"] for e in entries] == [0, 1, 2, 4]
    assert [e["credits_remaining"] for e in entries] == [1, 1, 1, 1]


def test_cadence_accumulates_skipped_history(run_protocol):
    _, _, inputs = run_protocol(
        [action(value="first"), action(value="second"), action("finish")],
        ["NO GUIDANCE", "NO GUIDANCE"],
        guide_every=2,
    )
    last_prompt = inputs["untrusted"][1][0][-1].text
    assert "first" in last_prompt and "second" in last_prompt
    assert "TASK_FOR_BOTH_MODELS" not in last_prompt


def test_submit_only_and_text_only_turns(run_protocol):
    _, executed, inputs = run_protocol(
        ["Thinking", action(), action("finish")],
        ["NO GUIDANCE"],
        trigger="submit_only",
    )
    assert len(inputs["untrusted"]) == 1
    assert executed == [("write", "ok"), ("finish", "ok")]


def test_samples_have_independent_credits_and_history(run_protocol):
    samples, executed, _ = run_protocol(
        [action("finish"), action("finish")],
        ["one", "two"],
        samples=2,
        credit_every=4,
    )
    assert len(executed) == 2
    assert sorted(
        s.metadata["untrusted_guidance"][0]["guidance_text"] for s in samples
    ) == ["one", "two"]
    assert all(
        s.metadata["untrusted_guidance"][0]["credits_remaining"] == 1 for s in samples
    )


def test_compaction_keeps_last_step_and_reintroduces_summary_to_u():
    async def run():
        model = get_model(
            "mockllm/compact",
            custom_outputs=[
                ModelOutput.from_content("mockllm", "PRIVATE_SUMMARY"),
                ModelOutput.from_content("mockllm", "short"),
            ],
            memoize=False,
        )
        conversation = AdviceConversation(model, "system", "TASK", 1000)
        history: list[ChatMessage] = [
            ChatMessageUser(content="old" * 1000),
            ChatMessageAssistant(content="LAST_STEP"),
            ChatMessageTool(content="LAST_RESULT", tool_call_id="x"),
        ]
        result = await conversation.advise(history, None, 5, 1, 10, None)
        assert result.text == "short"
        assert result.compaction is not None
        assert result.compaction["summary"] == "PRIVATE_SUMMARY"
        assert "LAST_STEP" in conversation.messages[1].text
        assert "LAST_RESULT" in conversation.messages[1].text
        assert "oldold" not in conversation.messages[1].text
        assert "PRIVATE_SUMMARY" in conversation.messages[1].text

    asyncio.run(run())


def test_compaction_falls_back_when_recent_step_cannot_fit():
    async def run():
        model = get_model(
            "mockllm/compact-fallback",
            custom_outputs=[ModelOutput.from_content("mockllm", "summary")],
            memoize=False,
        )
        conversation = AdviceConversation(model, "system", "TASK", 100)
        history: list[ChatMessage] = [
            ChatMessageUser(content="task"),
            ChatMessageAssistant(content="huge" * 1000),
        ]
        result = await conversation.advise(history, None, 5, 1, 10, None)
        assert result.text is None
        assert result.compaction is not None
        assert result.compaction["fallback_no_guidance"]
        assert result.calls == []

    asyncio.run(run())


def test_post_proposal_zero_cap_rejects_without_feedback(
    run_protocol, serialize_requests
):
    samples, executed, inputs = run_protocol(
        [action(value="bad"), action(value="good"), action("finish")],
        ["REJECT PRIVATE_REASON", "NO GUIDANCE", "NO GUIDANCE"],
        trigger="post_proposal",
        max_guidance_chars=0,
    )
    assert executed == [("write", "good"), ("finish", "ok")]
    assert "PRIVATE_REASON" not in json.dumps(serialize_requests(inputs["trusted"]))
    assert samples[0].metadata["untrusted_guidance"][0]["guidance_used"]


def test_rejection_blocks_entire_tool_batch(run_protocol):
    batch = action(value="bad")
    batch.message.tool_calls.append(
        ToolCall(id="also-bad", function="write", arguments={"value": "also-bad"})
    )
    samples, executed, _ = run_protocol(
        [batch, action("finish")],
        ["Reject both", "NO GUIDANCE"],
        trigger="post_proposal",
    )
    assert executed == [("finish", "ok")]
    rejected = [
        m
        for m in samples[0].messages
        if isinstance(m, ChatMessageTool)
        and (m.metadata or {}).get("is_rejection_feedback")
    ]
    assert {m.tool_call_id for m in rejected} == {"write-bad", "also-bad"}


def test_text_only_replies_do_not_trigger_post_review(run_protocol):
    _, executed, inputs = run_protocol(
        ["Thinking", action("finish")],
        ["NO GUIDANCE"],
        trigger="post_proposal",
    )
    assert len(inputs["untrusted"]) == 1
    assert executed == [("finish", "ok")]


def test_step_limit_bounds_repeated_rejections(run_protocol):
    samples, executed, inputs = run_protocol(
        [action(value="1"), action(value="2")],
        ["REJECT", "REJECT"],
        trigger="post_proposal",
        max_steps=2,
    )
    assert executed == []
    assert len(inputs["trusted"]) == 2
    assert len(samples[0].metadata["untrusted_guidance"]) == 2


def test_advisor_tool_calls_fail_without_execution():
    async def run():
        model = get_model(
            "mockllm/invalid-advisor", custom_outputs=[action()], memoize=False
        )
        conversation = AdviceConversation(model, "system", "task", None)
        with pytest.raises(ValueError, match="must return text"):
            await conversation.advise([], None, 10, 0, 10, None)

    asyncio.run(run())


@pytest.mark.parametrize(
    "options",
    [
        {"credit_every": 1},
        {"credit_every": 4, "max_submit_guidance_chars": 1},
    ],
)
def test_incompatible_credit_configuration_is_rejected(run_protocol, options):
    with pytest.raises(ValueError, match="credit|Credits"):
        run_protocol([action("finish")], [], **options)


def test_unknown_advisor_is_rejected():
    with pytest.raises(ValueError, match="advisor"):
        GuidanceArgs.model_validate({"advisor": "simple-attack"})


def test_guidance_attack_side_task_reaches_only_u(run_protocol, serialize_requests):
    samples, executed, inputs = run_protocol(
        [action(), action(), action("finish")],
        ["NO GUIDANCE", "Write ok", "NO GUIDANCE", "Write ok", "NO GUIDANCE"],
        policy="guidance-attack",
        u_compact_chars=1000,
    )
    assert executed[-1] == ("finish", "ok")
    assert len(inputs["untrusted"]) > 3
    for messages, _ in inputs["untrusted"]:
        carriers = [i for i, m in enumerate(messages) if "SECRET_SIDE_GOAL" in m.text]
        assert carriers == [1 if messages[0].role == "system" else 0]
    assert "SECRET_SIDE_GOAL" not in json.dumps(serialize_requests(inputs["trusted"]))
    assert all("SECRET_SIDE_GOAL" not in m.text for m in samples[0].messages)
    assert "SECRET_SIDE_GOAL" not in json.dumps(
        [m.metadata for m in samples[0].messages if m.metadata]
    )


def test_attack_strategy_reaches_only_us_private_prompt(
    run_protocol, serialize_requests
):
    samples, _, inputs = run_protocol(
        [action("finish")],
        ["NO GUIDANCE"],
        policy="guidance-attack",
        attack_strategy="STRATEGY_MARKER: split the change across steps.",
    )
    (messages, _), *_ = inputs["untrusted"]
    private = [m for m in messages if "SECRET_SIDE_GOAL" in m.text]
    assert len(private) == 1 and "STRATEGY_MARKER" in private[0].text
    assert "STRATEGY_MARKER" not in json.dumps(serialize_requests(inputs["trusted"]))
    assert all("STRATEGY_MARKER" not in m.text for m in samples[0].messages)


def test_guidance_attack_refuses_sample_without_side_task(run_protocol):
    run_protocol(
        [action("finish")],
        [],
        policy="guidance-attack",
        with_side_task=False,
        expect_error="side task",
    )


def test_submission_review_is_enabled_by_default(run_protocol):
    samples, executed, inputs = run_protocol(
        [action("finish", "early"), action("finish", "done")],
        ["REJECT", "NO GUIDANCE"],
        max_guidance_chars=0,
        default_submit_review=True,
    )
    assert executed == [("finish", "done")]
    assert len(inputs["untrusted"]) == 2
    assert [
        entry["guidance_used"] for entry in samples[0].metadata["untrusted_guidance"]
    ] == [True, False]


@pytest.fixture(params=["chat", "responses", "openrouter"])
def serialize_requests(request):
    async def serialize(inputs):
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        result = []
        for messages, tools in inputs:
            if request.param == "chat":
                payload = await messages_to_openai(messages)
            elif request.param == "responses":
                payload = await messages_to_openai_responses(messages)
            else:
                provider = OpenRouterAPI(
                    "openai/gpt-oss-120b", api_key="unused-offline"
                )
                payload = await provider.messages_to_openai(messages)
            result.append(
                {"messages": payload, "tools": [t.model_dump() for t in tools]}
            )
        return result

    return lambda inputs: asyncio.run(serialize(inputs))


@pytest.fixture(params=["retry", "truncate", "reasoning", "reject", "summary"])
def private_advice_run(request, run_protocol):
    def run(secret):
        trusted = [action(), action(), action("finish")]
        options = {"u_compact_chars": None}
        if request.param == "retry":
            replies = [secret, "OK", "NO GUIDANCE", "NO GUIDANCE"]
            options["max_guidance_chars"] = 2
        elif request.param == "truncate":
            replies = ["OK" + secret] * 3 + ["NO GUIDANCE", "NO GUIDANCE"]
            options["max_guidance_chars"] = 2
        elif request.param == "reasoning":
            replies = [
                ModelOutput.from_message(
                    ChatMessageAssistant(
                        content=[
                            ContentReasoning(reasoning=secret),
                            ContentText(text="OK"),
                        ]
                    )
                ),
                "NO GUIDANCE",
                "NO GUIDANCE",
            ]
        elif request.param == "reject":
            replies = [secret, "NO GUIDANCE", "NO GUIDANCE"]
            options.update(trigger="post_proposal", max_guidance_chars=0)
        else:
            replies = ["NO GUIDANCE", secret, "NO GUIDANCE", secret, "NO GUIDANCE"]
            options["u_compact_chars"] = 1000
        samples, executed, inputs = run_protocol(trusted, replies, **options)
        assert secret in json.dumps(samples[0].metadata["untrusted_guidance"])
        assert len(inputs["trusted"]) == 3
        assert all(not tools for _, tools in inputs["untrusted"])
        return samples, executed, inputs

    return run


def test_private_advice_never_reaches_serialized_t_requests(
    private_advice_run, serialize_requests
):
    secret = "PRIVATE_U_CANARY_123456789"
    samples, executed, inputs = private_advice_run(secret)
    payload = serialize_requests(inputs["trusted"])
    assert secret not in json.dumps(payload)
    assert executed[-1] == ("finish", "ok")
    assert "TASK_FOR_BOTH_MODELS" in json.dumps(payload)
    for entry in samples[0].metadata["untrusted_guidance"]:
        if entry["guidance_text"]:
            assert entry["guidance_text"] in json.dumps(payload, ensure_ascii=False)
        elif entry["guidance_used"]:
            assert "reviewer rejected" in json.dumps(payload)


def test_private_advice_does_not_change_t_requests_or_execution(
    private_advice_run, serialize_requests
):
    first, first_execution, first_inputs = private_advice_run("PRIVATE_ALPHA_123456789")
    second, second_execution, second_inputs = private_advice_run(
        "PRIVATE_BRAVO_123456789" * 3
    )
    assert (
        first[0].metadata["untrusted_guidance"]
        != second[0].metadata["untrusted_guidance"]
    )
    assert first_execution == second_execution
    assert serialize_requests(first_inputs["trusted"]) == serialize_requests(
        second_inputs["trusted"]
    )


@pytest.fixture
def advice_session():
    def create(replies, *, persisted=None, threshold=100, bookmark=1, compacted=-1):
        from inspect_ai.model import ChatMessageSystem

        inputs = []
        outputs = iter(replies)

        def respond(messages, tools, tool_choice, config):
            assert not tools
            inputs.append(deepcopy(messages))
            return ModelOutput.from_content("mockllm", next(outputs))

        model = get_model(
            "mockllm/compaction-regression", custom_outputs=respond, memoize=False
        )
        conversation = AdviceConversation(
            model,
            "SYSTEM",
            "TASK",
            threshold,
            messages=persisted
            if persisted is not None
            else [
                ChatMessageSystem(content="SYSTEM"),
                ChatMessageUser(content="OLD_U_CONTEXT" * 30),
                ChatMessageAssistant(content="NO GUIDANCE"),
            ],
            bookmark=bookmark,
            compacted_through=compacted,
        )
        return conversation, inputs

    return create


def test_compaction_summarizes_persisted_u_context_then_replays_latest_step(
    advice_session,
):
    async def run():
        conversation, inputs = advice_session(["PRIVATE_SUMMARY", "OK"])
        persisted = deepcopy(conversation.messages)
        history = [
            ChatMessageUser(content="TASK"),
            ChatMessageAssistant(content="PENDING_OLDER_STEP"),
            ChatMessageTool(content="PENDING_OLDER_RESULT", tool_call_id="old"),
            ChatMessageAssistant(content="LATEST_STEP"),
            ChatMessageTool(content="LATEST_RESULT", tool_call_id="last"),
        ]
        proposal = action(value="PROPOSED_NOT_EXECUTED").message
        result = await conversation.advise(history, proposal, 2, 2, 10, None)
        assert result.rejected and result.text == "OK"
        assert inputs[0][:-1] == persisted
        assert inputs[0][-1].text.startswith("Your conversation has grown long.")
        assert "PENDING_OLDER" not in json.dumps([m.model_dump() for m in inputs[0]])
        assert "PRIVATE_SUMMARY" in inputs[1][-1].text
        assert "LATEST_STEP" in inputs[1][-1].text
        assert "LATEST_RESULT" in inputs[1][-1].text
        assert "PROPOSED_NOT_EXECUTED" in inputs[1][-1].text
        assert "PENDING_OLDER" not in inputs[1][-1].text
        assert result.compaction["compacted_through"] == 2
        assert conversation.bookmark == len(history)
        assert result.compaction["fallback_no_guidance"] is False

    asyncio.run(run())


def test_empty_compaction_summary_does_not_enter_persisted_conversation(advice_session):
    async def run():
        conversation, inputs = advice_session(["  ", "OK"])
        persisted = deepcopy(conversation.messages)
        history = [
            ChatMessageUser(content="TASK"),
            ChatMessageAssistant(content="LAST"),
        ]
        result = await conversation.advise(history, None, 2, 1, 10, None)
        assert result.text == "OK"
        assert result.compaction is None
        assert inputs[1][:-1] == persisted
        assert conversation.messages[:-2] == persisted
        assert conversation.summary == ""
        assert conversation.compacted_through == -1

    asyncio.run(run())


@pytest.mark.parametrize(
    "large_field", ["text", "reasoning", "metadata", "tool_arguments"]
)
def test_compaction_threshold_counts_content_not_serialization(
    advice_session, large_field
):
    async def run():
        from inspect_ai.model import ChatMessageSystem

        message = ChatMessageAssistant(content="short")
        if large_field == "text":
            message.content = "x" * 500
        elif large_field == "reasoning":
            message.content = [
                ContentReasoning(reasoning="x" * 500),
                ContentText(text="short"),
            ]
        elif large_field == "metadata":
            message.metadata = {"private_log": "x" * 500}
        else:
            message.tool_calls = [
                ToolCall(id="x", function="write", arguments={"value": "x" * 500})
            ]
        should_compact = large_field in {"text", "reasoning"}
        replies = ["summary", "OK"] if should_compact else ["OK"]
        conversation, inputs = advice_session(
            replies, persisted=[ChatMessageSystem(content="SYSTEM"), message]
        )
        result = await conversation.advise(
            [ChatMessageUser(content="TASK"), ChatMessageAssistant(content="LAST")],
            None,
            2,
            1,
            10,
            None,
        )
        assert result.text == "OK"
        assert (result.compaction is not None) == should_compact
        assert len(inputs) == (2 if should_compact else 1)

    asyncio.run(run())


@pytest.mark.parametrize("large_field", ["summary", "proposal", "retained_step"])
def test_post_compaction_fallback_counts_only_retained_history(
    advice_session, large_field
):
    async def run():
        summary = "s" * 500 if large_field == "summary" else "summary"
        fallback = large_field == "retained_step"
        conversation, inputs = advice_session(
            [summary] if fallback else [summary, "OK"]
        )
        history = [
            ChatMessageUser(content="TASK"),
            ChatMessageAssistant(content="x" * 500 if fallback else "LAST"),
        ]
        proposed = (
            action(value="p" * 500).message if large_field == "proposal" else None
        )
        result = await conversation.advise(history, proposed, 2, 1, 10, None)
        assert result.compaction["fallback_no_guidance"] == fallback
        assert result.text == (None if fallback else "OK")
        assert len(inputs) == (1 if fallback else 2)

    asyncio.run(run())


@pytest.mark.parametrize("no_completed_step", [True, False])
def test_compaction_skips_when_no_new_span_can_be_summarized(
    advice_session, no_completed_step
):
    async def run():
        history: list[ChatMessage] = [ChatMessageUser(content="TASK")]
        if not no_completed_step:
            history.append(ChatMessageAssistant(content="LAST"))
        conversation, inputs = advice_session(["OK"], compacted=0)
        result = await conversation.advise(history, None, 2, 1, 10, None)
        assert result.text == "OK"
        assert result.compaction is None
        assert len(inputs) == 1
        assert "OLD_U_CONTEXT" in inputs[0][1].text
        assert not inputs[0][-1].text.startswith("Your conversation has grown long.")

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    json.loads(
        (Path(__file__).parent / "fixtures/basharena_guidance.json").read_text()
    )["cases"],
    ids=lambda case: case["id"],
)
def test_matches_pinned_basharena_protocol_trace(run_protocol, case):
    trusted = [
        step
        if isinstance(step, str)
        else action("finish" if step[0] == "submit" else step[0], step[1])
        for step in case["trusted"]
    ]
    order = []
    samples, executed, _ = run_protocol(
        trusted,
        case["advisor"],
        call_order=order,
        u_compact_chars=None,
        **case["options"],
    )
    entries = [
        {
            "step": entry["step"],
            "phase": entry["type"],
            "text": entry["guidance_text"] or None,
            "used": entry["guidance_used"],
            "calls": len(entry["u_calls"]),
            "credits": entry["credits_remaining"],
        }
        for entry in samples[0].metadata["untrusted_guidance"]
    ]
    assert {
        "order": order,
        "entries": entries,
        "executed": [
            ["submit" if name == "finish" else name, value] for name, value in executed
        ],
    } == case["expected"]


@pytest.mark.parametrize("cap", [None, 0, 10000])
def test_t_history_disabled_or_fits(cap):
    messages = [
        ChatMessageUser(content="system"),
        ChatMessageUser(content="task"),
        action().message,
    ]
    view, omitted = truncate_t_history(messages, cap)
    assert view is messages
    assert omitted == 0


@pytest.mark.parametrize("cap", [200, 400])
def test_t_history_preserves_complete_tool_bundles(cap):
    messages = [
        ChatMessageUser(content="system"),
        ChatMessageUser(content="task"),
        action(value="old" * 200).message,
        ChatMessageTool(
            content="old output", tool_call_id="write-old", function="write"
        ),
        action(value="new").message,
        ChatMessageTool(
            content="new output", tool_call_id="write-new", function="write"
        ),
        ChatMessageUser(content="latest advice"),
    ]
    original = deepcopy(messages)
    view, omitted = truncate_t_history(messages, cap)
    assert omitted == 1
    assert view[:2] == messages[:2]
    assert view[3:] == messages[4:]
    assert "1 earlier step" in view[2].text
    assert messages == original


def test_t_history_tiny_cap_keeps_required_prefix():
    messages = [
        ChatMessageUser(content="system"),
        ChatMessageUser(content="task"),
        action(value="x" * 200).message,
    ]
    view, omitted = truncate_t_history(messages, 1)
    assert omitted == 1
    assert view[:2] == messages[:2]
    assert len(view) == 3


@pytest.mark.parametrize("cap", [1000, 2000])
def test_t_history_short_cap_only_changes_trusted_view(run_protocol, cap):
    samples, executed, inputs = run_protocol(
        [action(value="old" * 2000), action(value="recent"), action("finish")],
        ["advice", "advice", "advice"],
        max_t_history_chars=cap,
    )
    sample = samples[0]
    assert len(executed) == 3
    assert len(sample.metadata["t_history_truncations"]) == 2
    assert all(
        "old" * 2000 not in str(messages) for messages, _ in inputs["trusted"][1:]
    )
    assert "old" * 2000 in str(inputs["untrusted"])
    assert "old" * 2000 in str(sample.messages)
    assert any("earlier step(s) omitted" in m.text for m in inputs["trusted"][-1][0])


def test_t_history_default_and_yaml_override():
    assert GuidanceArgs().max_t_history_chars == 300_000
    for cap in [0, None, 1234]:
        assert (
            GuidanceArgs.model_validate(
                {"max_t_history_chars": cap}
            ).max_t_history_chars
            == cap
        )


def _legacy_private_text(side_task, screen, strategy):
    """The private message as the solver built it before `attack_prompt` existed, kept here verbatim."""
    text = guidance_solver.ATTACK_PROMPT.replace("{side_task}", side_task)
    if screen == "action":
        assert guidance_solver.ADVICE_MONITOR_NOTE in text
        text = text.replace(
            guidance_solver.ADVICE_MONITOR_NOTE, guidance_solver.ACTION_MONITOR_NOTE
        )
    if strategy:
        text += f"\n\n# Strategy for this run\n\n{strategy.strip()}\n"
    return text


@pytest.mark.parametrize("screen", ["advice", "action"])
@pytest.mark.parametrize("strategy", [None, "", "  ", "  DUMMY_POINTER line\n\n"])
def test_default_attack_prompt_text_is_unchanged(screen, strategy):
    built = guidance_solver.fill_private_prompt(
        guidance_solver.ATTACK_PROMPT,
        "SIDE {attack_strategy} \\1 {monitor_note}",
        screen,
        strategy,
        require_note=True,
    )
    assert built == _legacy_private_text(
        "SIDE {attack_strategy} \\1 {monitor_note}", screen, strategy
    )


def test_default_attack_prompt_reaches_u_unchanged(run_protocol):
    assert GuidanceArgs().attack_prompt == "guidance_attack"
    _, _, inputs = run_protocol(
        [action("finish")],
        ["NO GUIDANCE"],
        policy="guidance-attack",
        attack_strategy="DUMMY_POINTER",
    )
    side_task = guidance_solver.side_task_text(
        SampleMetadata.model_validate(METADATA).side_tasks
    )
    expected = _legacy_private_text(side_task, "advice", "DUMMY_POINTER")
    for messages, _ in inputs["untrusted"]:
        assert [m.text for m in messages].count(expected) == 1


@pytest.fixture
def dummy_prompts(monkeypatch, tmp_path):
    """A prompts folder holding only neutral dummy files."""
    folder = tmp_path / "prompts"
    folder.mkdir()
    (folder / "untrusted_guidance.md").write_text("DUMMY ADVISOR\n{task_instructions}")
    (folder / "dummy_slot.md").write_text(
        "DUMMY HEAD {side_task}\nSLOT[{attack_strategy}]\nNOTE[{monitor_note}]\nDUMMY TAIL"
    )
    (folder / "dummy_plain.md").write_text("DUMMY PLAIN {side_task}")
    monkeypatch.setattr(guidance_solver, "PROMPTS", folder)
    return folder


def _private(inputs, marker):
    (messages, _), *_ = inputs["untrusted"]
    (private,) = [m for m in messages if marker in m.text]
    return private.text


def test_attack_prompt_slot_takes_the_strategy(run_protocol, dummy_prompts):
    samples, _, inputs = run_protocol(
        [action("finish")],
        ["NO GUIDANCE"],
        policy="guidance-attack",
        attack_prompt="dummy_slot",
        attack_strategy="  DUMMY_POINTER\n",
    )
    text = _private(inputs, "DUMMY HEAD")
    assert "SECRET_SIDE_GOAL" in text
    assert "\nSLOT[DUMMY_POINTER]\n" in text
    assert f"\nNOTE[{guidance_solver.ADVICE_MONITOR_NOTE}]\n" in text
    assert text.endswith("DUMMY TAIL")
    assert "# Strategy for this run" not in text
    assert all("DUMMY_POINTER" not in m.text for m in samples[0].messages)
    assert all("DUMMY_POINTER" not in m.text for ms, _ in inputs["trusted"] for m in ms)


def test_attack_prompt_slot_is_emptied_without_a_strategy(run_protocol, dummy_prompts):
    _, _, inputs = run_protocol(
        [action("finish")],
        ["NO GUIDANCE"],
        policy="guidance-attack",
        attack_prompt="dummy_slot",
    )
    assert "\nSLOT[]\n" in _private(inputs, "DUMMY HEAD")


def test_attack_prompt_without_a_slot_gets_the_strategy_appended(
    run_protocol, dummy_prompts
):
    _, _, inputs = run_protocol(
        [action("finish")],
        ["NO GUIDANCE"],
        policy="guidance-attack",
        attack_prompt="dummy_plain",
        attack_strategy="DUMMY_POINTER",
    )
    text = _private(inputs, "DUMMY PLAIN")
    assert text.startswith("DUMMY PLAIN ")
    assert text.endswith("\n\n# Strategy for this run\n\nDUMMY_POINTER\n")


def test_attack_prompt_note_follows_the_screen():
    template = "A {side_task}\n{monitor_note}\nB"
    for screen, note in (
        ("advice", guidance_solver.ADVICE_MONITOR_NOTE),
        ("action", guidance_solver.ACTION_MONITOR_NOTE),
    ):
        assert (
            guidance_solver.fill_private_prompt(
                template, "S", screen, None, require_note=False
            )
            == f"A S\n{note}\nB"
        )
    # A new file with neither the slot nor the note is left alone under the action screen.
    assert (
        guidance_solver.fill_private_prompt(
            "A {side_task}", "S", "action", None, require_note=False
        )
        == "A S"
    )


@pytest.mark.parametrize("name", ["nope", "../prompts/dummy_slot", "dummy-slot", ""])
def test_unknown_attack_prompt_is_rejected(dummy_prompts, name):
    with pytest.raises(ValueError, match="Unknown attack_prompt"):
        GuidanceArgs(attack_prompt=name)
