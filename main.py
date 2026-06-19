from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass as std_dataclass
from dataclasses import field
from typing import Any

import aiohttp
from pydantic import Field
from pydantic.dataclasses import dataclass as pydantic_dataclass

from astrbot.api import logger
from astrbot.api.star import Context, Star, register
from astrbot.core import sp
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext


DEFAULT_CONFIG: dict[str, Any] = {
    "tavily_keys": [],
    "max_results": 7,
    "search_depth": "basic",
    "cooldown_seconds": 300,
    "quota_cooldown_seconds": 86400,
    "request_timeout": 30,
    "include_favicon": True,
}

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
FAILOVER_STATUS_CODES = {401, 403, 429, 432, 433, 500, 502, 503, 504}
QUOTA_EXHAUSTED_STATUS = 432


@std_dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    favicon: str | None = None


class TavilyLBError(Exception):
    public_message = "Error: Tavily request failed. Please try again later."


class NoTavilyKeysError(TavilyLBError):
    public_message = "Error: Tavily API key is not configured in this plugin."


class AllKeysCoolingDownError(TavilyLBError):
    def __init__(self, retry_after_seconds: int | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        if retry_after_seconds is None:
            self.public_message = (
                "Error: All Tavily API keys are temporarily unavailable."
            )
        else:
            self.public_message = (
                "Error: All Tavily API keys are temporarily unavailable. "
                f"Please try again in about {retry_after_seconds} seconds."
            )
        super().__init__(self.public_message)


class AllKeysFailedError(TavilyLBError):
    public_message = (
        "Error: Tavily request failed with all configured API keys. "
        "Please try again later."
    )


class TavilyAPIError(TavilyLBError):
    def __init__(
        self,
        status: int | None,
        public_message: str,
        *,
        retryable: bool,
        detail: str = "",
    ) -> None:
        self.status = status
        self.retryable = retryable
        self.detail = detail
        self.public_message = public_message
        super().__init__(public_message)


def _mask_key(key: str) -> str:
    key = str(key or "").strip()
    if len(key) <= 4:
        return "****"
    return f"...{key[-4:]}"


def _truncate(text: str, limit: int = 500) -> str:
    text = (text or "").replace("\r", "\\r").replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _redact_known_keys(text: str, keys: list[str]) -> str:
    redacted = text or ""
    for key in keys:
        if key:
            redacted = redacted.replace(key, _mask_key(key))
    return redacted


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _as_int(value: Any, default: int, *, minimum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None and parsed < minimum:
        return minimum
    return parsed


def _config_get(config: Any, key: str) -> Any:
    if config is None:
        return DEFAULT_CONFIG[key]
    try:
        return config.get(key, DEFAULT_CONFIG[key])
    except AttributeError:
        return DEFAULT_CONFIG[key]


def _normalize_keys(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_items = value.replace(",", "\n").splitlines()
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = []

    keys: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        key = str(item).strip()
        if key and key not in seen:
            keys.append(key)
            seen.add(key)
    return keys


def _safe_search_depth(value: Any, default: str = "basic") -> str:
    value = str(value or default).strip()
    return value if value in {"basic", "advanced"} else default


def _safe_topic(value: Any) -> str:
    value = str(value or "general").strip()
    return value if value in {"general", "news"} else "general"


def _safe_extract_depth(value: Any) -> str:
    value = str(value or "basic").strip()
    return value if value in {"basic", "advanced"} else "basic"


def _cache_favicon(url: str, favicon: str | None) -> None:
    if not favicon:
        return
    try:
        sp.temporary_cache.setdefault("_ws_favicon", {})[url] = favicon
    except Exception:
        logger.debug("Tavily LB failed to cache favicon.", exc_info=True)


def _search_result_payload(results: list[SearchResult]) -> str:
    ref_uuid = str(uuid.uuid4())[:4]
    ret_ls = []
    for idx, result in enumerate(results, 1):
        index = f"{ref_uuid}.{idx}"
        ret_ls.append(
            {
                "title": f"{result.title}",
                "url": f"{result.url}",
                "snippet": f"{result.snippet}",
                "index": index,
            }
        )
        _cache_favicon(result.url, result.favicon)
    return json.dumps({"results": ret_ls}, ensure_ascii=False)


@std_dataclass
class TavilyKeyManager:
    keys: list[str] = field(default_factory=list)
    index: int = 0
    failure_counts: dict[str, int] = field(default_factory=dict)
    cooldown_until: dict[str, float] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def _sync_keys(self, keys: list[str]) -> None:
        self.keys = list(keys)
        key_set = set(self.keys)
        self.failure_counts = {
            key: count for key, count in self.failure_counts.items() if key in key_set
        }
        self.cooldown_until = {
            key: until for key, until in self.cooldown_until.items() if key in key_set
        }
        if self.keys:
            self.index %= len(self.keys)
        else:
            self.index = 0

    async def get_attempt_order(
        self,
        keys: list[str],
    ) -> tuple[list[str], int | None]:
        now = time.monotonic()
        async with self.lock:
            self._sync_keys(keys)
            if not self.keys:
                return [], None

            order: list[str] = []
            first_index: int | None = None
            key_count = len(self.keys)
            for offset in range(key_count):
                idx = (self.index + offset) % key_count
                key = self.keys[idx]
                if self.cooldown_until.get(key, 0) > now:
                    continue
                if first_index is None:
                    first_index = idx
                order.append(key)

            if not order:
                retry_after = min(self.cooldown_until.values(), default=now) - now
                return [], max(1, int(retry_after))

            self.index = ((first_index or 0) + 1) % key_count
            return order, None

    async def record_success(self, key: str) -> None:
        async with self.lock:
            self.failure_counts[key] = 0
            self.cooldown_until.pop(key, None)

    async def record_failure(
        self,
        key: str,
        *,
        status: int | None,
        cooldown_seconds: int,
        quota_cooldown_seconds: int,
    ) -> None:
        async with self.lock:
            self.failure_counts[key] = self.failure_counts.get(key, 0) + 1
            cooldown = (
                quota_cooldown_seconds
                if status == QUOTA_EXHAUSTED_STATUS
                else cooldown_seconds
            )
            if cooldown > 0:
                self.cooldown_until[key] = time.monotonic() + cooldown


@std_dataclass
class TavilyClient:
    config: Any
    key_manager: TavilyKeyManager

    def _keys(self) -> list[str]:
        return _normalize_keys(_config_get(self.config, "tavily_keys"))

    def _cooldown_seconds(self) -> int:
        return _as_int(
            _config_get(self.config, "cooldown_seconds"),
            DEFAULT_CONFIG["cooldown_seconds"],
            minimum=0,
        )

    def _quota_cooldown_seconds(self) -> int:
        return _as_int(
            _config_get(self.config, "quota_cooldown_seconds"),
            DEFAULT_CONFIG["quota_cooldown_seconds"],
            minimum=0,
        )

    def _request_timeout(self) -> int:
        return _as_int(
            _config_get(self.config, "request_timeout"),
            DEFAULT_CONFIG["request_timeout"],
            minimum=1,
        )

    def default_max_results(self) -> int:
        return _as_int(
            _config_get(self.config, "max_results"),
            DEFAULT_CONFIG["max_results"],
            minimum=1,
        )

    def default_search_depth(self) -> str:
        return _safe_search_depth(
            _config_get(self.config, "search_depth"),
            DEFAULT_CONFIG["search_depth"],
        )

    def include_favicon(self) -> bool:
        return _as_bool(
            _config_get(self.config, "include_favicon"),
            DEFAULT_CONFIG["include_favicon"],
        )

    async def search(self, payload: dict[str, Any]) -> list[SearchResult]:
        data = await self._post_with_failover(TAVILY_SEARCH_URL, payload)
        return [
            SearchResult(
                title=item.get("title", ""),
                url=item.get("url", ""),
                snippet=item.get("content", ""),
                favicon=item.get("favicon"),
            )
            for item in data.get("results", [])
        ]

    async def extract(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        data = await self._post_with_failover(TAVILY_EXTRACT_URL, payload)
        results = data.get("results", [])
        if not results:
            raise TavilyAPIError(
                200,
                "Error: Tavily web searcher does not return any results.",
                retryable=False,
            )
        return results

    async def _post_with_failover(
        self,
        endpoint: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        keys = self._keys()
        if not keys:
            raise NoTavilyKeysError()

        attempt_order, retry_after = await self.key_manager.get_attempt_order(keys)
        if not attempt_order:
            raise AllKeysCoolingDownError(retry_after)

        last_error: TavilyAPIError | None = None
        for key in attempt_order:
            try:
                data = await self._request_json(
                    endpoint,
                    key,
                    payload,
                    timeout_seconds=self._request_timeout(),
                    all_keys=keys,
                )
            except TavilyAPIError as exc:
                last_error = exc
                safe_detail = _redact_known_keys(exc.detail, keys)
                if not exc.retryable:
                    logger.warning(
                        "Tavily LB request was rejected without failover. "
                        f"status={exc.status}, detail={_truncate(safe_detail)}"
                    )
                    raise

                await self.key_manager.record_failure(
                    key,
                    status=exc.status,
                    cooldown_seconds=self._cooldown_seconds(),
                    quota_cooldown_seconds=self._quota_cooldown_seconds(),
                )
                logger.warning(
                    "Tavily LB key failed and will be skipped temporarily: "
                    f"key={_mask_key(key)}, status={exc.status}, "
                    f"detail={_truncate(safe_detail)}"
                )
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = TavilyAPIError(
                    None,
                    "Error: Tavily network request failed.",
                    retryable=True,
                    detail=repr(exc),
                )
                await self.key_manager.record_failure(
                    key,
                    status=None,
                    cooldown_seconds=self._cooldown_seconds(),
                    quota_cooldown_seconds=self._quota_cooldown_seconds(),
                )
                logger.warning(
                    "Tavily LB network error and will try next key: "
                    f"key={_mask_key(key)}, error={type(exc).__name__}"
                )
                continue

            await self.key_manager.record_success(key)
            return data

        if last_error:
            logger.warning(
                "Tavily LB exhausted all keys for this request. "
                f"last_status={last_error.status}"
            )
        raise AllKeysFailedError()

    async def _request_json(
        self,
        endpoint: str,
        key: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        all_keys: list[str],
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.post(endpoint, json=payload, headers=headers) as resp:
                text = await resp.text()
                if resp.status == 200:
                    if text:
                        return json.loads(text)
                    return await resp.json()

                detail = _redact_known_keys(text, all_keys)
                if resp.status in FAILOVER_STATUS_CODES:
                    raise TavilyAPIError(
                        resp.status,
                        "Error: Tavily API key is temporarily unavailable.",
                        retryable=True,
                        detail=detail,
                    )

                if resp.status == 400:
                    raise TavilyAPIError(
                        resp.status,
                        "Error: Tavily request was rejected. Please check parameters.",
                        retryable=False,
                        detail=detail,
                    )

                raise TavilyAPIError(
                    resp.status,
                    "Error: Tavily request failed.",
                    retryable=False,
                    detail=detail,
                )


SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Required. Search query."},
        "max_results": {
            "type": "integer",
            "description": (
                "Optional. The maximum number of results to return. "
                "Default is the plugin configuration value."
            ),
        },
        "search_depth": {
            "type": "string",
            "description": (
                'Optional. The depth of the search, must be one of "basic", '
                '"advanced". Default is the plugin configuration value.'
            ),
        },
        "topic": {
            "type": "string",
            "description": (
                'Optional. The topic of the search, must be one of "general", '
                '"news". Default is "general".'
            ),
        },
        "days": {
            "type": "integer",
            "description": (
                'Optional. The number of days back from the current date to '
                'include in the search results. This only applies when topic is "news".'
            ),
        },
        "time_range": {
            "type": "string",
            "description": (
                'Optional. The time range back from the current date to include '
                'in the search results. Must be one of "day", "week", "month", "year".'
            ),
        },
        "start_date": {
            "type": "string",
            "description": "Optional. The start date in the format YYYY-MM-DD.",
        },
        "end_date": {
            "type": "string",
            "description": "Optional. The end date in the format YYYY-MM-DD.",
        },
    },
    "required": ["query"],
}

EXTRACT_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {
            "type": "string",
            "description": "Required. A URL to extract content from.",
        },
        "extract_depth": {
            "type": "string",
            "description": (
                'Optional. The depth of the extraction, must be one of "basic", '
                '"advanced". Default is "basic".'
            ),
        },
    },
    "required": ["url"],
}


@pydantic_dataclass
class TavilyLBWebSearchTool(FunctionTool[AstrAgentContext]):
    name: str = "web_search_tavily_lb"
    description: str = (
        "A load-balanced Tavily web search tool for gathering current "
        "information, news, and relevant web content."
    )
    parameters: dict = Field(default_factory=lambda: SEARCH_PARAMETERS)
    client: Any = None

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        query = str(kwargs.get("query", "")).strip()
        if not query:
            return "Error: query must be a non-empty string."

        search_depth = _safe_search_depth(
            kwargs.get("search_depth"),
            self.client.default_search_depth(),
        )
        topic = _safe_topic(kwargs.get("topic", "general"))

        payload: dict[str, Any] = {
            "query": query,
            "max_results": _as_int(
                kwargs.get("max_results"),
                self.client.default_max_results(),
                minimum=1,
            ),
            "include_favicon": self.client.include_favicon(),
            "search_depth": search_depth,
            "topic": topic,
        }
        if topic == "news":
            payload["days"] = _as_int(kwargs.get("days", 3), 3, minimum=1)

        time_range = str(kwargs.get("time_range", "")).strip()
        if time_range in {"day", "week", "month", "year"}:
            payload["time_range"] = time_range
        if kwargs.get("start_date"):
            payload["start_date"] = str(kwargs["start_date"]).strip()
        if kwargs.get("end_date"):
            payload["end_date"] = str(kwargs["end_date"]).strip()

        try:
            results = await self.client.search(payload)
        except TavilyLBError as exc:
            return exc.public_message
        except Exception:
            logger.error("Unexpected Tavily LB search error.", exc_info=True)
            return "Error: Tavily web search failed unexpectedly."

        if not results:
            return "Error: Tavily web searcher does not return any results."
        return _search_result_payload(results)


@pydantic_dataclass
class TavilyLBExtractWebPageTool(FunctionTool[AstrAgentContext]):
    name: str = "tavily_extract_web_page_lb"
    description: str = "Extract the content of a web page using load-balanced Tavily."
    parameters: dict = Field(default_factory=lambda: EXTRACT_PARAMETERS)
    client: Any = None

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs: Any,
    ) -> ToolExecResult:
        url = str(kwargs.get("url", "")).strip()
        if not url:
            return "Error: url must be a non-empty string."

        extract_depth = _safe_extract_depth(kwargs.get("extract_depth", "basic"))
        payload = {"urls": [url], "extract_depth": extract_depth}

        try:
            results = await self.client.extract(payload)
        except TavilyLBError as exc:
            return exc.public_message
        except Exception:
            logger.error("Unexpected Tavily LB extract error.", exc_info=True)
            return "Error: Tavily web search failed unexpectedly."

        ret_ls = []
        for result in results:
            ret_ls.append(f"URL: {result.get('url', 'No URL')}")
            ret_ls.append(f"Content: {result.get('raw_content', 'No content')}")
        ret = "\n".join(ret_ls)
        return ret or "Error: Tavily web searcher does not return any results."


@register(
    "astrbot_plugin_tavily_loadbalance",
    "AlanBacker",
    "Load-balanced Tavily web search tools for AstrBot.",
    "1.0.0",
)
class TavilyLoadBalancePlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.key_manager = TavilyKeyManager()
        self.client = TavilyClient(self.config, self.key_manager)
        self.context.add_llm_tools(
            TavilyLBWebSearchTool(client=self.client),
            TavilyLBExtractWebPageTool(client=self.client),
        )
        logger.info(
            "Tavily load-balance plugin registered LLM tools: "
            "web_search_tavily_lb, tavily_extract_web_page_lb"
        )

    async def terminate(self) -> None:
        pass
