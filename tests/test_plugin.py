"""Unit tests for YuanbaoWebSearchTool and YuanbaoSearchPlugin."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def _ensure_astrbot_stubs() -> None:
    """Install lightweight AstrBot stubs when running tests standalone."""
    try:
        import astrbot.api.star  # noqa: F401

        return
    except ImportError:
        pass

    from typing import Generic, TypeVar

    from pydantic.dataclasses import dataclass as pydantic_dataclass

    TContext = TypeVar("TContext")

    astrbot_mod = types.ModuleType("astrbot")
    core_mod = types.ModuleType("astrbot.core")
    core_mod.sp = SimpleNamespace(temporary_cache={})
    agent_mod = types.ModuleType("astrbot.core.agent")
    tool_mod = types.ModuleType("astrbot.core.agent.tool")

    @pydantic_dataclass
    class FunctionTool(Generic[TContext]):
        name: str = ""
        description: str = ""
        parameters: dict = None  # type: ignore[assignment]
        handler: object = None
        handler_module_path: str | None = None
        active: bool = True

    class ToolSet:
        def __init__(self, tools=None) -> None:
            self.tools = list(tools or [])

        def add_tool(self, tool) -> None:
            self.remove_tool(tool.name)
            self.tools.append(tool)

        def remove_tool(self, name: str) -> None:
            self.tools = [t for t in self.tools if t.name != name]

        def get_tool(self, name: str):
            return next((t for t in self.tools if t.name == name), None)

        def names(self) -> list[str]:
            return [t.name for t in self.tools]

    tool_mod.FunctionTool = FunctionTool
    tool_mod.ToolSet = ToolSet
    tool_mod.ToolExecResult = str

    ctx_mod = types.ModuleType("astrbot.core.astr_agent_context")
    ctx_mod.AstrAgentContext = object

    api_mod = types.ModuleType("astrbot.api")
    api_mod.AstrBotConfig = dict
    api_mod.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = object
    filter_ns = SimpleNamespace(
        PermissionType=SimpleNamespace(ADMIN="admin"),
        on_llm_request=lambda **k: lambda fn: fn,
        permission_type=lambda *a, **k: lambda fn: fn,
        command=lambda *a, **k: lambda fn: fn,
    )
    event_mod.filter = filter_ns

    provider_mod = types.ModuleType("astrbot.api.provider")
    provider_mod.ProviderRequest = SimpleNamespace

    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context) -> None:
            self.context = context

    star_mod.Star = Star
    star_mod.Context = object
    star_mod.register = lambda *a, **k: lambda cls: cls

    for name, mod in {
        "astrbot": astrbot_mod,
        "astrbot.core": core_mod,
        "astrbot.core.agent": agent_mod,
        "astrbot.core.agent.tool": tool_mod,
        "astrbot.core.astr_agent_context": ctx_mod,
        "astrbot.api": api_mod,
        "astrbot.api.event": event_mod,
        "astrbot.api.provider": provider_mod,
        "astrbot.api.star": star_mod,
    }.items():
        sys.modules[name] = mod


_ensure_astrbot_stubs()

from astrbot.core import sp  # noqa: E402
from astrbot.core.agent.tool import FunctionTool, ToolSet  # noqa: E402

from client import (  # noqa: E402
    YuanbaoAPIError,
    YuanbaoSearchResponse,
    YuanbaoSearchResult,
)
from main import YuanbaoSearchPlugin  # noqa: E402
from tool import YuanbaoWebSearchTool  # noqa: E402


def _make_context() -> MagicMock:
    ctx = MagicMock()
    ctx.added_tools = []
    ctx.add_llm_tools.side_effect = lambda *tools: ctx.added_tools.extend(tools)
    tool_mgr = MagicMock()
    ctx.get_llm_tool_manager.return_value = tool_mgr
    return ctx


def test_metadata_and_conf_schema_files_valid():
    schema_path = PLUGIN_DIR / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["secret_id"]["secret"] is True
    assert schema["secret_key"]["secret"] is True
    assert schema["session_umos"]["_special"] == "umo"
    assert schema["edition"]["options"] == ["auto", "lite", "standard", "flagship"]

    meta_text = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
    assert "name: astrbot_plugin_yuanbao_search" in meta_text
    assert "author: Penistrong" in meta_text


def test_tool_schema_valid_draft202012():
    tool = YuanbaoWebSearchTool()
    jsonschema.validate(tool.parameters, jsonschema.Draft202012Validator.META_SCHEMA)
    assert tool.name == "web_search_yuanbao"
    assert tool.parameters["required"] == ["query"]
    assert set(tool.parameters["properties"].keys()) >= {
        "query",
        "max_results",
        "mode",
        "industry",
        "site",
        "freshness",
        "open_summary",
        "deeplinks",
    }


@pytest.mark.asyncio
async def test_tool_call_formats_results_and_caches_favicon():
    ctx = _make_context()
    plugin = YuanbaoSearchPlugin(
        ctx,
        {
            "enable": True,
            "secret_id": "AKID1234567890",
            "secret_key": "SECRET1234567890",
            "default_max_results": 5,
        },
    )
    plugin.client.search = AsyncMock(
        return_value=YuanbaoSearchResponse(
            query="AstrBot",
            version="flagship",
            request_id="req-xyz",
            results=[
                YuanbaoSearchResult(
                    title="AstrBot GitHub",
                    url="https://github.com/AstrBotDevs/AstrBot",
                    snippet="Multi-platform LLM chatbot framework",
                    date="2026/11/26 09:00:00",
                    site="GitHub",
                    favicon="https://github.com/favicon.ico",
                    authority_level=4,
                ),
                YuanbaoSearchResult(
                    title="Second Result",
                    url="https://example.com/2",
                    snippet="Another snippet",
                ),
            ],
        )
    )

    if isinstance(sp.temporary_cache, dict):
        sp.temporary_cache["_ws_favicon"] = {}

    raw = await plugin.search_tool.call(None, query="AstrBot", max_results=1)
    parsed = json.loads(raw)
    assert parsed["edition"] == "flagship"
    assert len(parsed["results"]) == 1
    assert parsed["results"][0]["title"] == "AstrBot GitHub"
    assert parsed["results"][0]["site"] == "GitHub"
    assert parsed["results"][0]["authority_level"] == 4
    assert "." in parsed["results"][0]["index"]
    if isinstance(sp.temporary_cache, dict):
        assert (
            sp.temporary_cache["_ws_favicon"]["https://github.com/AstrBotDevs/AstrBot"]
            == "https://github.com/favicon.ico"
        )


@pytest.mark.asyncio
async def test_tool_call_handles_missing_credentials_and_api_errors():
    ctx = _make_context()
    plugin = YuanbaoSearchPlugin(ctx, {"enable": True})
    msg = await plugin.search_tool.call(None, query="hello")
    assert msg.startswith("Error:")
    assert "SecretId" in msg

    plugin.config["secret_id"] = "AKID1234567890"
    plugin.config["secret_key"] = "SECRET1234567890"
    plugin.client.search = AsyncMock(
        side_effect=YuanbaoAPIError(
            "Tencent Yuanbao Search failed [InternalError]: boom"
        )
    )
    err_msg = await plugin.search_tool.call(None, query="hello")
    assert "InternalError" in err_msg


@pytest.mark.asyncio
async def test_on_llm_request_session_routing_and_builtin_override():
    ctx = _make_context()
    plugin = YuanbaoSearchPlugin(
        ctx,
        {
            "enable": True,
            "session_filter_mode": "whitelist",
            "session_umos": ["SnowLuma:*:759405694", "agent_wechat:GroupMessage:*"],
            "override_builtin_web_search": True,
        },
    )

    builtin_deepseek = FunctionTool(
        name="web_search_deepseek",
        description="builtin",
        parameters={"type": "object", "properties": {}},
    )
    other_tool = FunctionTool(
        name="get_weather",
        description="weather",
        parameters={"type": "object", "properties": {}},
    )

    # Matching UMO: adds yuanbao tool and strips builtin web_search_deepseek
    allowed_event = SimpleNamespace(
        unified_msg_origin="SnowLuma:GroupMessage:759405694"
    )
    req_allowed = SimpleNamespace(func_tool=ToolSet([builtin_deepseek, other_tool]))
    await plugin.on_llm_request(allowed_event, req_allowed)
    assert set(req_allowed.func_tool.names()) == {"web_search_yuanbao", "get_weather"}

    # Non-matching UMO: removes yuanbao tool and keeps builtin search untouched
    blocked_event = SimpleNamespace(unified_msg_origin="qq_official:FriendMessage:999")
    req_blocked = SimpleNamespace(
        func_tool=ToolSet([plugin.search_tool, builtin_deepseek, other_tool])
    )
    await plugin.on_llm_request(blocked_event, req_blocked)
    assert set(req_blocked.func_tool.names()) == {"web_search_deepseek", "get_weather"}


@pytest.mark.asyncio
async def test_on_llm_request_preserves_existing_wrapped_tool():
    ctx = _make_context()
    plugin = YuanbaoSearchPlugin(ctx, {"enable": True})

    wrapped_sentinel = FunctionTool(
        name="web_search_yuanbao",
        description="wrapped",
        parameters={"type": "object", "properties": {}},
    )
    event = SimpleNamespace(unified_msg_origin="SnowLuma:GroupMessage:1")
    req = SimpleNamespace(func_tool=ToolSet([wrapped_sentinel]))

    await plugin.on_llm_request(event, req)
    assert req.func_tool.get_tool("web_search_yuanbao") is wrapped_sentinel


@pytest.mark.asyncio
async def test_yuanbao_admin_commands_and_terminate():
    ctx = _make_context()
    plugin = YuanbaoSearchPlugin(
        ctx,
        {
            "enable": True,
            "secret_id": "AKIDabcd1234efgh",
            "secret_key": "SUPER_SECRET_SHOULD_NEVER_PRINT",
            "extra_credentials": [
                {
                    "__template_key": "credential",
                    "name": "backup",
                    "secret_id": "AKID999900001111",
                    "secret_key": "BACKUP_SECRET",
                }
            ],
        },
    )
    plugin.client.search = AsyncMock(
        return_value=YuanbaoSearchResponse(
            query="量子计算",
            version="standard",
            request_id="req-test-1",
            results=[
                YuanbaoSearchResult(
                    title="量子计算最新进展",
                    url="https://example.com/quantum",
                    snippet="摘要",
                    site="科技日报",
                )
            ],
        )
    )

    status_event = SimpleNamespace(
        message_str="/yuanbao status",
        unified_msg_origin="SnowLuma:FriendMessage:770560618",
        plain_result=lambda text: text,
    )
    status_out = [res async for res in plugin.yuanbao_command(status_event)]
    assert len(status_out) == 1
    assert "AKID****efgh" in status_out[0]
    assert "AKID****1111" in status_out[0]
    assert "SUPER_SECRET_SHOULD_NEVER_PRINT" not in status_out[0]
    assert "BACKUP_SECRET" not in status_out[0]

    test_event = SimpleNamespace(
        message_str="/yuanbao test 量子计算",
        unified_msg_origin="SnowLuma:FriendMessage:770560618",
        plain_result=lambda text: text,
    )
    test_out = [res async for res in plugin.yuanbao_command(test_event)]
    assert len(test_out) == 1
    assert "元宝搜索测试成功" in test_out[0]
    assert "req-test-1" in test_out[0]
    assert "量子计算最新进展" in test_out[0]

    await plugin.terminate()
    ctx.get_llm_tool_manager().remove_func.assert_called_once_with("web_search_yuanbao")
