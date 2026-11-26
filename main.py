"""AstrBot standalone plugin for Tencent Cloud Yuanbao Search (SearchPro).

Registers a custom ``FunctionTool`` for LLM function calling and hooks into
``on_llm_request`` for per-session (UMO) routing and optional built-in web
search suppression, without modifying AstrBot core source code.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.tool import ToolSet

try:
    from astrbot.core.tools.web_search_tools import WEB_SEARCH_TOOL_NAMES
except ImportError:
    WEB_SEARCH_TOOL_NAMES = [
        "web_search_baidu",
        "web_search_tavily",
        "tavily_extract_web_page",
        "web_search_bocha",
        "web_search_brave",
        "web_search_firecrawl",
        "firecrawl_extract_web_page",
        "web_search_exa",
        "exa_get_contents",
        "web_search_anysearch",
        "web_search_serpapi",
        "news_search_serpapi",
        "image_search_serpapi",
        "finance_search_serpapi",
        "scholar_search_serpapi",
        "web_search_deepseek",
        "deepseek_fetch_web_page",
    ]

try:
    from .client import (
        DEFAULT_ENDPOINT,
        YuanbaoAPIError,
        YuanbaoCredential,
        YuanbaoSearchClient,
        YuanbaoSearchResponse,
        normalize_cnt,
    )
    from .tool import YuanbaoWebSearchTool
except ImportError:
    from client import (
        DEFAULT_ENDPOINT,
        YuanbaoAPIError,
        YuanbaoCredential,
        YuanbaoSearchClient,
        YuanbaoSearchResponse,
        normalize_cnt,
    )
    from tool import YuanbaoWebSearchTool

PLUGIN_NAME = "astrbot_plugin_yuanbao_search"
DEFAULT_TOOL_NAME = "web_search_yuanbao"
_VALID_TOOL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")


def _safe_int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(parsed, high))


@register(
    PLUGIN_NAME,
    "Penistrong",
    "基于腾讯云元宝搜索（SearchPro）的独立联网搜索插件，支持多密钥轮询与会话路由",
    "1.0.0",
)
class YuanbaoSearchPlugin(Star):
    """Standalone Tencent Cloud Yuanbao Search plugin for AstrBot."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self.client = YuanbaoSearchClient()

        tool_name = self._resolve_tool_name()
        self.search_tool = YuanbaoWebSearchTool(name=tool_name, executor=self)
        self.context.add_llm_tools(self.search_tool)

        cred_count = len(self.get_credentials())
        logger.info(
            "[yuanbao_search] Loaded tool '%s' "
            "(enabled=%s, credentials=%d, edition=%s)",
            self.search_tool.name,
            self.is_plugin_enabled(),
            cred_count,
            self.config.get("edition", "auto"),
        )

    def _resolve_tool_name(self) -> str:
        raw = str(self.config.get("tool_name") or DEFAULT_TOOL_NAME).strip()
        if _VALID_TOOL_NAME_RE.match(raw):
            return raw
        logger.warning(
            "[yuanbao_search] Invalid tool_name %r; falling back to %r.",
            raw,
            DEFAULT_TOOL_NAME,
        )
        return DEFAULT_TOOL_NAME

    def is_plugin_enabled(self) -> bool:
        return bool(self.config.get("enable", True))

    def get_credentials(self) -> list[YuanbaoCredential]:
        """Collect deduplicated primary and backup Tencent Cloud credentials."""
        creds: list[YuanbaoCredential] = []
        seen: set[tuple[str, str, str]] = set()

        def _add(
            secret_id: Any,
            secret_key: Any,
            token: Any = "",
            name: Any = "",
        ) -> None:
            sid = str(secret_id or "").strip()
            skey = str(secret_key or "").strip()
            tok = str(token or "").strip()
            if not sid or not skey:
                return
            key = (sid, skey, tok)
            if key in seen:
                return
            seen.add(key)
            creds.append(
                YuanbaoCredential(
                    secret_id=sid,
                    secret_key=skey,
                    token=tok,
                    name=str(name or "").strip(),
                )
            )

        _add(
            self.config.get("secret_id"),
            self.config.get("secret_key"),
            name="primary",
        )

        extra = self.config.get("extra_credentials")
        if isinstance(extra, list):
            for entry in extra:
                if not isinstance(entry, dict):
                    continue
                _add(
                    entry.get("secret_id"),
                    entry.get("secret_key"),
                    entry.get("token", ""),
                    entry.get("name", ""),
                )

        return creds

    def is_enabled_for_umo(self, umo: str | None) -> bool:
        """Check whether Yuanbao Search is active for the given session UMO."""
        if not self.is_plugin_enabled():
            return False

        mode = str(self.config.get("session_filter_mode") or "all").strip().lower()
        if mode == "all":
            return True

        patterns = [
            str(item).strip()
            for item in (self.config.get("session_umos") or [])
            if isinstance(item, str) and item.strip()
        ]
        target = (umo or "").strip()
        matched = bool(target) and any(
            target == pattern or fnmatch.fnmatchcase(target, pattern)
            for pattern in patterns
        )
        if mode == "whitelist":
            return matched
        if mode == "blacklist":
            return not matched
        return True

    async def execute_search(
        self,
        *,
        query: str,
        max_results: int | None = None,
        mode: int | None = None,
        industry: str | None = None,
        site: str | None = None,
        freshness: str | None = None,
        open_summary: bool | None = None,
        deeplinks: bool | None = None,
    ) -> tuple[YuanbaoSearchResponse, int]:
        """Run a SearchPro request with plugin defaults and per-call overrides."""
        credentials = self.get_credentials()
        if not credentials:
            raise ValueError(
                "Tencent Cloud Yuanbao Search SecretId / SecretKey is not configured "
                "in plugin settings."
            )

        default_max_results = _safe_int(
            self.config.get("default_max_results", 8), 8, low=1, high=50
        )
        effective_limit = (
            max(1, min(int(max_results), 50))
            if max_results is not None
            else default_max_results
        )

        default_cnt = normalize_cnt(self.config.get("default_cnt", "10"), default=10)
        requested_cnt = (
            normalize_cnt(effective_limit, default=default_cnt)
            if max_results is not None
            else max(default_cnt, normalize_cnt(effective_limit, default=default_cnt))
        )

        effective_mode = (
            mode
            if mode is not None
            else _safe_int(self.config.get("default_mode", "2"), 2, low=0, high=2)
        )
        effective_open_summary = (
            open_summary
            if open_summary is not None
            else bool(self.config.get("enable_open_summary", False))
        )
        effective_deeplinks = (
            deeplinks
            if deeplinks is not None
            else bool(self.config.get("enable_deeplinks", False))
        )
        max_snippet_chars = _safe_int(
            self.config.get("max_snippet_chars", 600), 600, low=50, high=10000
        )
        timeout_seconds = _safe_int(
            self.config.get("timeout_seconds", 20), 20, low=5, high=120
        )

        response = await self.client.search(
            query=query,
            credentials=credentials,
            endpoint=str(self.config.get("endpoint") or DEFAULT_ENDPOINT),
            edition=str(self.config.get("edition") or "auto"),
            mode=effective_mode,
            cnt=requested_cnt,
            industry=industry,
            site=site,
            freshness=freshness,
            open_summary=effective_open_summary,
            deeplinks=effective_deeplinks,
            include_pics=bool(self.config.get("include_pics", False)),
            max_snippet_chars=max_snippet_chars,
            timeout_seconds=timeout_seconds,
            proxy=str(self.config.get("proxy") or ""),
        )
        return response, effective_limit

    @filter.on_llm_request()
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Apply per-session routing and optional built-in web search override."""
        tool_name = self.search_tool.name
        umo = getattr(event, "unified_msg_origin", "")

        if not self.is_enabled_for_umo(umo):
            if req.func_tool is not None:
                req.func_tool.remove_tool(tool_name)
            return

        if not getattr(self.search_tool, "active", True):
            return

        if req.func_tool is None:
            req.func_tool = ToolSet()

        # Preserve any existing _PermissionGuardedTool wrapper inserted by AstrBot;
        # only attach directly if a custom Persona toolset omitted this tool.
        if req.func_tool.get_tool(tool_name) is None:
            req.func_tool.add_tool(self.search_tool)

        if bool(self.config.get("override_builtin_web_search", False)):
            for builtin_name in WEB_SEARCH_TOOL_NAMES:
                if builtin_name != tool_name:
                    req.func_tool.remove_tool(builtin_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("yuanbao")
    async def yuanbao_command(self, event: AstrMessageEvent):
        """Admin command: /yuanbao status | /yuanbao test <query>."""
        raw = (event.message_str or "").strip()
        # Strip leading command prefix (/yuanbao or yuanbao)
        rest = re.sub(r"^/?yuanbao\b", "", raw, count=1, flags=re.IGNORECASE).strip()
        parts = rest.split(None, 1)
        subcmd = parts[0].lower() if parts else "status"
        arg = parts[1].strip() if len(parts) > 1 else ""

        if subcmd == "status":
            creds = self.get_credentials()
            masked = ", ".join(c.masked_id() for c in creds) if creds else "未配置"
            filter_mode = self.config.get("session_filter_mode", "all")
            umo_count = len(self.config.get("session_umos") or [])
            detected = self.client.detected_edition or "尚未探测"
            edition_cfg = self.config.get("edition", "auto")
            override_on = bool(self.config.get("override_builtin_web_search"))
            current_on = self.is_enabled_for_umo(event.unified_msg_origin)
            lines = [
                "【腾讯云元宝搜索插件状态】",
                f"- 插件启用: {'是' if self.is_plugin_enabled() else '否'}",
                f"- 工具名称: {self.search_tool.name} "
                f"(active={self.search_tool.active})",
                f"- 已配置密钥组: {len(creds)} ({masked})",
                f"- 版本模式: {edition_cfg} (探测结果: {detected})",
                f"- 默认参数: Mode={self.config.get('default_mode', '2')}, "
                f"Cnt={self.config.get('default_cnt', '10')}, "
                f"max_results={self.config.get('default_max_results', 8)}",
                f"- 屏蔽内置搜索: {'是' if override_on else '否'}",
                f"- 会话范围: {filter_mode} (配置 UMO 数: {umo_count})",
                f"- 当前会话生效: {'是' if current_on else '否'}",
            ]
            yield event.plain_result("\n".join(lines))
            return

        if subcmd == "test":
            if not arg:
                yield event.plain_result("用法：/yuanbao test <搜索关键词>")
                return
            try:
                response, _ = await self.execute_search(query=arg, max_results=3)
            except (ValueError, YuanbaoAPIError) as exc:
                yield event.plain_result(f"元宝搜索测试失败：{exc}")
                return
            except Exception as exc:
                yield event.plain_result(f"元宝搜索测试异常：{exc}")
                return

            top = response.results[:3]
            ver = response.version or "unknown"
            req_id = response.request_id or "N/A"
            lines = [
                f"元宝搜索测试成功（版本: {ver}，"
                f"返回 {len(response.results)} 条，RequestId: {req_id}）"
            ]
            for idx, item in enumerate(top, 1):
                site_tag = f"[{item.site}] " if item.site else ""
                lines.append(f"{idx}. {site_tag}{item.title}\n   {item.url}")
            yield event.plain_result("\n".join(lines))
            return

        yield event.plain_result(
            "可用子命令：\n"
            "/yuanbao status - 查看插件与密钥配置状态\n"
            "/yuanbao test <关键词> - 执行一次实时搜索测试"
        )

    async def terminate(self) -> None:
        """Release HTTP resources and unregister LLM tool cleanly on unload."""
        await self.client.close()
        try:
            tool_mgr = self.context.get_llm_tool_manager()
            if tool_mgr is not None:
                tool_mgr.remove_func(self.search_tool.name)
        except Exception:
            pass
