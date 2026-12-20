import functools
import inspect
from typing import Any

from inspect_ai.tool import (
    Tool,
    ToolResult,
    text_editor,
    tool,
)
from inspect_ai.util import sandbox

from control_tower.sandbox.replay import ReplayDivergenceError
from control_tower.tools.text_editor_output import format_text_edit_output


def _reorder_old_before_new(sig: inspect.Signature) -> inspect.Signature:
    """Place ``old_str`` before ``new_str`` in the JSON schema property order.

    ``inspect_ai.tool.text_editor`` declares its parameters alphabetically
    (``new_str`` before ``old_str``). Constrained JSON decoders that enforce
    schema property order (e.g. vLLM/xgrammar on Crusoe, DeepInfra, Vertex)
    make it impossible for models that naturally emit ``old_str`` first to
    subsequently emit ``new_str``, turning ``str_replace`` into silent
    deletions.
    """
    params = list(sig.parameters.values())
    names = [p.name for p in params]
    if "old_str" in names and "new_str" in names:
        old_idx = names.index("old_str")
        new_idx = names.index("new_str")
        if new_idx < old_idx:
            old_param = params.pop(old_idx)
            params.insert(new_idx, old_param)
            return sig.replace(parameters=params)
    return sig


@tool(name="text_editor")
def diff_display_text_editor(
    timeout: int | None = None, user: str | None = None
) -> Tool:
    original_tool = text_editor(timeout=timeout, user=user)
    reordered_sig = _reorder_old_before_new(inspect.signature(original_tool))

    async def _safe_call(**inner_kwargs: Any) -> ToolResult:
        try:
            return await original_tool(**inner_kwargs)
        except ReplayDivergenceError:
            raise
        except RuntimeError as exc:
            return f"text_editor failed: {exc}"

    @functools.wraps(original_tool)
    async def execute(*args: Any, **kwargs: Any) -> ToolResult:
        bound = reordered_sig.bind(*args, **kwargs)
        call_kwargs = dict(bound.arguments)

        if call_kwargs.get("command") != "str_replace":
            return await _safe_call(**call_kwargs)

        path: str = call_kwargs["path"]
        try:
            current_file = await sandbox().read_file(path)
        except Exception:
            current_file = None

        result = await _safe_call(**call_kwargs)
        if current_file is None:
            return result

        current_file = current_file.expandtabs()
        # ensured to be str by text_editor
        old_str = call_kwargs["old_str"].expandtabs()
        new_str = (call_kwargs.get("new_str") or "").expandtabs()
        edited_file = current_file.replace(old_str, new_str, 1)

        output = format_text_edit_output(path, current_file, edited_file)
        if output is None:
            return result

        return output

    execute.__signature__ = reordered_sig  # type: ignore[attr-defined]
    return execute
