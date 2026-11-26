"""AstrBot FunctionTool wrapper for Tencent Cloud Yuanbao Search (SearchPro)."""

from __future__ import annotations

import json
import uuid
from typing import Any

from astrbot.core import sp
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass as pydantic_dataclass

try:
    from .client import YuanbaoAPIError, YuanbaoSearchResult
except ImportError:
    from client import YuanbaoAPIError, YuanbaoSearchResult


def _cache_favicon(url: str, favicon: str | None) -> None:
    if not favicon or not url:
        return
    try:
        cache = sp.temporary_cache
        if isinstance(cache, dict):
            cache.setdefault("_ws_favicon", {})[url] = favicon
    except Exception:
        pass


def format_search_payload(
    results: list[YuanbaoSearchResult],
    *,
    edition: str = "",
    msg: str = "",
) -> str:
    """Serialize normalized Yuanbao results into AstrBot-compatible tool JSON."""
    ref_uuid = str(uuid.uuid4())[:4]
    items: list[dict[str, Any]] = []
    for idx, result in enumerate(results, 1):
        entry: dict[str, Any] = {
            "title": result.title,
            "url": result.url,
            "snippet": result.snippet,
            "index": f"{ref_uuid}.{idx}",
        }
        if result.date:
            entry["date"] = result.date
        if result.site:
            entry["site"] = result.site
        if result.authority_level is not None:
            entry["authority_level"] = result.authority_level
        if result.deeplinks:
            entry["deeplinks"] = result.deeplinks
        if result.pics:
            entry["pics"] = result.pics
        items.append(entry)
        _cache_favicon(result.url, result.favicon)

    payload: dict[str, Any] = {"results": items}
    if edition:
        payload["edition"] = edition
    if msg:
        payload["notice"] = msg
    return json.dumps(payload, ensure_ascii=False)


@pydantic_dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class YuanbaoWebSearchTool(FunctionTool[AstrAgentContext]):
    """LLM tool backed by Tencent Cloud Yuanbao Search (SearchPro)."""

    name: str = "web_search_yuanbao"
    description: str = (
        "Search the web using Tencent Cloud Yuanbao Search (SearchPro) for current "
        "information, Chinese & global public web pages, and authoritative Tencent "
        "ecosystem vertical sources. Supports freshness time filters, vertical "
        "industry filters (gov/news/acad/finance), and domain include/exclude filters."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Required. Search query keywords.",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": (
                        "Optional. Maximum number of results to return (1-50). "
                        "Defaults to the plugin configured limit."
                    ),
                },
                "mode": {
                    "type": "integer",
                    "enum": [0, 1, 2],
                    "description": (
                        "Optional. Source type (not supported on lite edition): "
                        "0 = public web, 1 = authoritative vertical sources, "
                        "2 = mixed results."
                    ),
                },
                "industry": {
                    "type": "string",
                    "enum": ["gov", "news", "acad", "finance"],
                    "description": (
                        "Optional. Vertical domain filter (unsupported on lite "
                        "edition): gov (government), news, acad (academic), or finance."
                    ),
                },
                "site": {
                    "type": "string",
                    "description": (
                        "Optional. Domain filter: pass a single domain like "
                        "'zhihu.com' to restrict search, or 'exclude:qq.com|sohu.com' "
                        "to exclude up to 5 domains."
                    ),
                },
                "freshness": {
                    "type": "string",
                    "description": (
                        "Optional. Recency filter: d[1-30] (recent N days, e.g. d7), "
                        "m[1-12] (recent N months, e.g. m3), y[1-5] (recent N years), "
                        "'YYYY-MM-DD', or 'YYYY-MM-DD,YYYY-MM-DD'."
                    ),
                },
                "open_summary": {
                    "type": "boolean",
                    "description": (
                        "Optional. Enable model-friendly refined summaries "
                        "(Switch=open_summary, flagship edition only)."
                    ),
                },
                "deeplinks": {
                    "type": "boolean",
                    "description": (
                        "Optional. Include attached sub-links per page "
                        "(flagship edition only)."
                    ),
                },
            },
            "required": ["query"],
        }
    )
    executor: Any = Field(default=None, repr=False)

    async def call(self, context, **kwargs) -> ToolExecResult:
        """Execute a Yuanbao web search query and return citation-indexed JSON."""
        if self.executor is None:
            return "Error: Yuanbao Search plugin is not initialized."

        query = str(kwargs.get("query") or "").strip()
        if not query:
            return "Error: query must not be empty."

        max_results: int | None = None
        if kwargs.get("max_results") is not None:
            try:
                max_results = max(1, min(int(kwargs["max_results"]), 50))
            except (TypeError, ValueError):
                return "Error: max_results must be an integer between 1 and 50."

        mode: int | None = None
        if kwargs.get("mode") is not None:
            try:
                mode = int(kwargs["mode"])
            except (TypeError, ValueError):
                return "Error: mode must be 0, 1, or 2."

        open_summary = kwargs.get("open_summary")
        if open_summary is not None and not isinstance(open_summary, bool):
            return "Error: open_summary must be a boolean."

        deeplinks = kwargs.get("deeplinks")
        if deeplinks is not None and not isinstance(deeplinks, bool):
            return "Error: deeplinks must be a boolean."

        try:
            response, effective_limit = await self.executor.execute_search(
                query=query,
                max_results=max_results,
                mode=mode,
                industry=kwargs.get("industry"),
                site=kwargs.get("site"),
                freshness=kwargs.get("freshness"),
                open_summary=open_summary,
                deeplinks=deeplinks,
            )
        except (ValueError, YuanbaoAPIError) as exc:
            return f"Error: {exc}"
        except Exception as exc:
            return f"Error: Yuanbao web search failed unexpectedly: {exc}"

        sliced = response.results[:effective_limit]
        if not sliced:
            notice = f" ({response.msg})" if response.msg else ""
            return f"Error: Tencent Yuanbao Search did not return any results{notice}."

        return format_search_payload(
            sliced,
            edition=response.version,
            msg=response.msg,
        )
