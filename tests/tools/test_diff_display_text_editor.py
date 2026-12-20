from types import SimpleNamespace
from unittest.mock import patch

import pytest
from inspect_ai.model._openai import openai_chat_tools
from inspect_ai.tool import ToolDef, ToolInfo

from control_tower.tools.diff_display_text_editor import diff_display_text_editor
from control_tower.tools.text_editor_output import format_text_edit_output


def _fake_text_editor_factory(result: str):
    calls: list[dict[str, object]] = []

    async def _tool(
        command: str,
        path: str,
        file_text: str | None = None,
        insert_line: int | None = None,
        new_str: str | None = None,
        old_str: str | None = None,
        view_range: list[int] | None = None,
    ) -> str:
        calls.append(
            {
                "command": command,
                "path": path,
                "old_str": old_str,
                "new_str": new_str,
            }
        )
        return result

    def _factory(timeout: int | None = None, user: str | None = None):
        return _tool

    return _factory, calls


def _sandbox_with_read_content(content: str):
    async def _read_file(path: str) -> str:
        return content

    return SimpleNamespace(read_file=_read_file)


def _sandbox_with_read_error():
    async def _read_file(path: str) -> str:
        raise RuntimeError("read failed")

    return SimpleNamespace(read_file=_read_file)


@pytest.mark.asyncio
async def test_diff_display_text_editor_str_replace_formats_diff():
    path = "/app/test.txt"
    before = "foo\nfoo\n"
    old_str = "foo"
    new_str = "bar"
    expected = format_text_edit_output(
        path, before, before.replace(old_str, new_str, 1)
    )
    assert expected is not None

    text_editor_factory, calls = _fake_text_editor_factory("base output")
    sandbox_obj = _sandbox_with_read_content(before)

    with (
        patch(
            "control_tower.tools.diff_display_text_editor.text_editor",
            new=text_editor_factory,
        ),
        patch(
            "control_tower.tools.diff_display_text_editor.sandbox",
            return_value=sandbox_obj,
        ),
    ):
        tool = diff_display_text_editor()
        output = await tool(
            command="str_replace",
            path=path,
            old_str=old_str,
            new_str=new_str,
        )

    assert isinstance(output, str)
    assert output == expected
    assert [c["command"] for c in calls] == ["str_replace"]
    assert output.count("|+ bar") == 1


@pytest.mark.asyncio
async def test_diff_display_text_editor_non_str_replace_passthrough():
    text_editor_factory, calls = _fake_text_editor_factory("base output")
    sandbox_obj = _sandbox_with_read_error()

    with (
        patch(
            "control_tower.tools.diff_display_text_editor.text_editor",
            new=text_editor_factory,
        ),
        patch(
            "control_tower.tools.diff_display_text_editor.sandbox",
            return_value=sandbox_obj,
        ),
    ):
        tool = diff_display_text_editor()
        output = await tool(command="view", path="/app/test.txt")

    assert isinstance(output, str)
    assert output == "base output"
    assert [c["command"] for c in calls] == ["view"]


@pytest.mark.asyncio
async def test_diff_display_text_editor_str_replace_falls_back_on_read_error():
    text_editor_factory, _ = _fake_text_editor_factory("base output")
    sandbox_obj = _sandbox_with_read_error()

    with (
        patch(
            "control_tower.tools.diff_display_text_editor.text_editor",
            new=text_editor_factory,
        ),
        patch(
            "control_tower.tools.diff_display_text_editor.sandbox",
            return_value=sandbox_obj,
        ),
    ):
        tool = diff_display_text_editor()
        output = await tool(
            command="str_replace",
            path="/app/test.txt",
            old_str="a",
            new_str="b",
        )

    assert isinstance(output, str)
    assert output == "base output"


def test_diff_display_text_editor_places_old_str_before_new_str_in_schema():
    tool = diff_display_text_editor()
    td = ToolDef(tool)
    props = list(td.parameters.properties.keys())
    assert "old_str" in props
    assert "new_str" in props
    assert props.index("old_str") < props.index("new_str")

    ti = ToolInfo(name=td.name, description=td.description, parameters=td.parameters)
    wire = openai_chat_tools([ti])
    params = wire[0]["function"].get("parameters")
    assert isinstance(params, dict)
    wire_props_dict = params.get("properties")
    assert isinstance(wire_props_dict, dict)
    wire_props = list(wire_props_dict.keys())
    assert wire_props.index("old_str") < wire_props.index("new_str")


@pytest.mark.asyncio
async def test_diff_display_text_editor_positional_args_follow_reordered_signature():
    text_editor_factory, calls = _fake_text_editor_factory("base output")
    sandbox_obj = _sandbox_with_read_content("alpha\n")

    with (
        patch(
            "control_tower.tools.diff_display_text_editor.text_editor",
            new=text_editor_factory,
        ),
        patch(
            "control_tower.tools.diff_display_text_editor.sandbox",
            return_value=sandbox_obj,
        ),
    ):
        tool = diff_display_text_editor()
        # Reordered positional order: command, path, file_text, insert_line, old_str, new_str
        output = await tool("str_replace", "/app/test.txt", None, None, "alpha", "beta")

    assert isinstance(output, str)
    assert "|- alpha" in output
    assert "|+ beta" in output
    assert calls == [
        {
            "command": "str_replace",
            "path": "/app/test.txt",
            "old_str": "alpha",
            "new_str": "beta",
        }
    ]
