"""Async Tencent Cloud Yuanbao Search (wsa SearchPro) API client.

Implements native TC3-HMAC-SHA256 signing without third-party SDK dependencies,
round-robin multi-credential failover, edition-aware parameter adaptation, and
defensive response parsing.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import aiohttp

DEFAULT_ENDPOINT = "wsa.tencentcloudapi.com"
TC3_SERVICE = "wsa"
TC3_ACTION = "SearchPro"
TC3_VERSION = "2025-05-08"
TC3_ALGORITHM = "TC3-HMAC-SHA256"
TC3_CONTENT_TYPE = "application/json; charset=utf-8"

VALID_CNT_VALUES = (10, 20, 30, 40, 50)
VALID_MODES = frozenset({0, 1, 2})
VALID_INDUSTRIES = frozenset({"gov", "news", "acad", "finance"})
VALID_EDITIONS = frozenset({"auto", "lite", "standard", "flagship"})

_RETRYABLE_HTTP_STATUSES = frozenset({401, 403, 429})
_RETRYABLE_ERROR_CODES = frozenset(
    {
        "UnauthorizedOperation",
        "RequestLimitExceeded",
        "ResourceUnavailable",
        "ResourceNotFound",
    }
)
_RETRYABLE_ERROR_PREFIXES = ("AuthFailure.", "LimitExceeded.")

_FRESHNESS_RELATIVE_RE = re.compile(r"^([dmy])(\d*)$")
_FRESHNESS_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:,(\d{4}-\d{2}-\d{2}))?$")
_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}$")


@dataclass(frozen=True, slots=True)
class YuanbaoCredential:
    """Single Tencent Cloud API credential pair with optional STS token."""

    secret_id: str
    secret_key: str
    token: str = ""
    name: str = ""

    def masked_id(self) -> str:
        """Return a log-safe masked SecretId."""
        sid = self.secret_id.strip()
        if len(sid) <= 8:
            return "***"
        return f"{sid[:4]}****{sid[-4:]}"


@dataclass(slots=True)
class YuanbaoSearchResult:
    """Normalized single search result from Yuanbao SearchPro."""

    title: str
    url: str
    snippet: str
    date: str = ""
    site: str = ""
    favicon: str | None = None
    score: float | None = None
    authority_level: int | float | None = None
    pics: list[dict[str, str]] | None = None
    deeplinks: list[dict[str, str]] | None = None


@dataclass(slots=True)
class YuanbaoSearchResponse:
    """Parsed SearchPro response envelope."""

    query: str
    results: list[YuanbaoSearchResult]
    version: str = ""
    msg: str = ""
    request_id: str = ""


class YuanbaoAPIError(RuntimeError):
    """Error raised when Tencent Cloud Yuanbao Search API fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        request_id: str = "",
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.request_id = request_id
        self.status_code = status_code
        self.retryable = retryable


def normalize_endpoint(endpoint: str | None) -> tuple[str, str, str]:
    """Normalize endpoint config into ``(url, host, canonical_uri)``.

    Args:
        endpoint: Hostname or full HTTP(S) URL.

    Returns:
        Tuple of request URL, Host header value, and canonical URI path.

    Raises:
        ValueError: If the endpoint is not a valid HTTP(S) host or URL.
    """
    raw = (endpoint or DEFAULT_ENDPOINT).strip()
    if not raw:
        raw = DEFAULT_ENDPOINT
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid Tencent Cloud endpoint: {endpoint!r}")
    canonical_uri = parsed.path or "/"
    url = f"{parsed.scheme}://{parsed.netloc}{canonical_uri}"
    return url, parsed.netloc, canonical_uri


def normalize_cnt(value: int | str | None, default: int = 10) -> int:
    """Snap any positive count into a valid SearchPro Cnt enum (10/20/30/40/50)."""
    try:
        num = int(value) if value is not None else default
    except (TypeError, ValueError):
        num = default
    for candidate in VALID_CNT_VALUES:
        if num <= candidate:
            return candidate
    return VALID_CNT_VALUES[-1]


def validate_freshness(value: str | None) -> str:
    """Validate Tencent Cloud SearchPro Freshness parameter.

    Accepted formats per official docs:
    - ``d[N]`` (N in 1..30, empty N defaults to 1)
    - ``m[N]`` (N in 1..12, empty N defaults to 1)
    - ``y[N]`` (N in 1..5, empty N defaults to 1)
    - ``yyyy-mm-dd`` (>= 1970-01-01)
    - ``yyyy-mm-dd,yyyy-mm-dd`` (start <= end, both >= 1970-01-01)

    Raises:
        ValueError: If the freshness expression is malformed or out of range.
    """
    text = (value or "").strip()
    if not text:
        return ""

    rel_match = _FRESHNESS_RELATIVE_RE.match(text)
    if rel_match:
        unit, raw_num = rel_match.groups()
        if not raw_num:
            return unit
        num = int(raw_num)
        limits = {"d": 30, "m": 12, "y": 5}
        if 1 <= num <= limits[unit]:
            return f"{unit}{num}"
        raise ValueError(
            f"freshness '{text}' out of range: '{unit}' supports 1-{limits[unit]}."
        )

    date_match = _FRESHNESS_DATE_RE.match(text)
    if date_match:
        start_str, end_str = date_match.groups()
        try:
            start_date = datetime.date.fromisoformat(start_str)
        except ValueError as exc:
            raise ValueError(f"Invalid start date in freshness: {start_str!r}") from exc
        min_date = datetime.date(1970, 1, 1)
        if start_date < min_date:
            raise ValueError("freshness date must not be earlier than 1970-01-01.")
        if end_str is None:
            return start_str
        try:
            end_date = datetime.date.fromisoformat(end_str)
        except ValueError as exc:
            raise ValueError(f"Invalid end date in freshness: {end_str!r}") from exc
        if end_date < min_date:
            raise ValueError("freshness date must not be earlier than 1970-01-01.")
        if end_date < start_date:
            raise ValueError("freshness end date must not be earlier than start date.")
        return f"{start_str},{end_str}"

    raise ValueError(
        "Invalid freshness format. Expected d[1-30], m[1-12], y[1-5], "
        "YYYY-MM-DD, or YYYY-MM-DD,YYYY-MM-DD."
    )


def validate_site(value: str | None) -> str:
    """Validate Tencent Cloud SearchPro Site parameter.

    Supports either a single domain (e.g. ``zhihu.com``) or exclusion syntax
    (e.g. ``exclude:qq.com|sohu.com``, up to 5 domains).
    """
    text = (value or "").strip()
    if not text:
        return ""

    if text.lower().startswith("exclude:"):
        raw_domains = text.split(":", 1)[1]
        domains = [
            d.strip().lower()
            for d in raw_domains.replace(",", "|").split("|")
            if d.strip()
        ]
        if not domains:
            raise ValueError("site exclude list must contain at least one domain.")
        if len(domains) > 5:
            raise ValueError("site exclude list supports at most 5 domains.")
        for domain in domains:
            if not _DOMAIN_RE.match(domain):
                raise ValueError(f"Invalid domain in site filter: {domain!r}")
        return "exclude:" + "|".join(domains)

    domain = text.lower()
    if not _DOMAIN_RE.match(domain):
        raise ValueError(
            f"Invalid site domain {value!r}. Expected a single domain like 'zhihu.com' "
            "or 'exclude:qq.com|sohu.com'."
        )
    return domain


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def build_tc3_headers(
    secret_id: str,
    secret_key: str,
    payload_bytes: bytes,
    *,
    host: str = DEFAULT_ENDPOINT,
    canonical_uri: str = "/",
    service: str = TC3_SERVICE,
    action: str = TC3_ACTION,
    version: str = TC3_VERSION,
    token: str = "",
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build signed Tencent Cloud API 3.0 (TC3-HMAC-SHA256) HTTP headers.

    Args:
        secret_id: Tencent Cloud CAM SecretId.
        secret_key: Tencent Cloud CAM SecretKey.
        payload_bytes: Exact UTF-8 JSON request body bytes to be sent.
        host: API host header value (without scheme).
        canonical_uri: Request path, typically ``"/"``.
        service: Tencent Cloud service short name (``"wsa"``).
        action: API action name (``"SearchPro"``).
        version: API version string (``"2025-05-08"``).
        token: Optional STS temporary security token.
        timestamp: Optional UNIX timestamp override for deterministic tests.

    Returns:
        Dictionary of HTTP headers ready to pass to ``aiohttp``.
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    date = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d"
    )

    hashed_payload = hashlib.sha256(payload_bytes).hexdigest()
    canonical_headers = (
        f"content-type:{TC3_CONTENT_TYPE}\n"
        f"host:{host.lower()}\n"
        f"x-tc-action:{action.lower()}\n"
    )
    signed_headers = "content-type;host;x-tc-action"
    canonical_request = (
        f"POST\n{canonical_uri}\n\n{canonical_headers}\n"
        f"{signed_headers}\n{hashed_payload}"
    )

    credential_scope = f"{date}/{service}/tc3_request"
    hashed_canonical_request = hashlib.sha256(
        canonical_request.encode("utf-8")
    ).hexdigest()
    string_to_sign = (
        f"{TC3_ALGORITHM}\n{ts}\n{credential_scope}\n{hashed_canonical_request}"
    )

    secret_date = _hmac_sha256(f"TC3{secret_key}".encode(), date)
    secret_service = _hmac_sha256(secret_date, service)
    secret_signing = _hmac_sha256(secret_service, "tc3_request")
    signature = hmac.new(
        secret_signing,
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    authorization = (
        f"{TC3_ALGORITHM} "
        f"Credential={secret_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )

    headers = {
        "Authorization": authorization,
        "Content-Type": TC3_CONTENT_TYPE,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": version,
    }
    if token:
        headers["X-TC-Token"] = token
    return headers


def is_retryable_tc_error(code: str) -> bool:
    """Return whether a Tencent Cloud error code warrants trying the next key."""
    if not code:
        return False
    if code in _RETRYABLE_ERROR_CODES:
        return True
    return code.startswith(_RETRYABLE_ERROR_PREFIXES)


def redact_secrets(text: str, credentials: list[YuanbaoCredential]) -> str:
    """Strip any configured SecretId / SecretKey / Token occurrences from text."""
    redacted = text
    for cred in credentials:
        for secret in (cred.secret_id, cred.secret_key, cred.token):
            if secret and secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def filter_payload_for_edition(payload: dict[str, Any], edition: str) -> dict[str, Any]:
    """Drop request parameters unsupported by the active Yuanbao Search edition."""
    filtered = dict(payload)
    if edition == "lite":
        for key in ("Mode", "Cnt", "Industry", "Switch", "Deeplinks"):
            filtered.pop(key, None)
    elif edition == "standard":
        for key in ("Switch", "Deeplinks"):
            filtered.pop(key, None)
    return filtered


def parse_pages(
    pages: list[Any],
    *,
    prefer_passage: bool = False,
    max_snippet_chars: int = 600,
    include_pics: bool = False,
    include_deeplinks: bool = False,
) -> list[YuanbaoSearchResult]:
    """Parse ``Response.Pages`` (array of JSON strings) into structured results."""
    results: list[YuanbaoSearchResult] = []
    limit = max(50, int(max_snippet_chars))

    for raw in pages or []:
        if isinstance(raw, str):
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
        elif isinstance(raw, dict):
            item = raw
        else:
            continue

        if not isinstance(item, dict):
            continue

        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url and not title:
            continue

        passage = str(item.get("passage") or "").strip()
        content = str(item.get("content") or "").strip()
        snippet = (passage or content) if prefer_passage else (content or passage)
        if len(snippet) > limit:
            snippet = snippet[:limit].rstrip() + "..."

        pics: list[dict[str, str]] | None = None
        if include_pics and isinstance(item.get("pics"), list):
            parsed_pics = []
            for pic in item["pics"]:
                if not isinstance(pic, dict):
                    continue
                origin_url = str(pic.get("origin_url") or "").strip()
                if not origin_url:
                    continue
                parsed_pics.append(
                    {
                        "caption": str(pic.get("caption") or "").strip(),
                        "origin_url": origin_url,
                    }
                )
            if parsed_pics:
                pics = parsed_pics

        deeplinks: list[dict[str, str]] | None = None
        if include_deeplinks and isinstance(item.get("deeplinks"), list):
            parsed_links = []
            for link in item["deeplinks"]:
                if not isinstance(link, dict):
                    continue
                link_url = str(link.get("url") or "").strip()
                if not link_url:
                    continue
                parsed_links.append(
                    {
                        "title": str(link.get("title") or "").strip(),
                        "url": link_url,
                    }
                )
            if parsed_links:
                deeplinks = parsed_links

        favicon_raw = item.get("favicon")
        favicon = (
            str(favicon_raw).strip()
            if isinstance(favicon_raw, str) and favicon_raw.strip()
            else None
        )

        results.append(
            YuanbaoSearchResult(
                title=title,
                url=url,
                snippet=snippet,
                date=str(item.get("date") or "").strip(),
                site=str(item.get("site") or "").strip(),
                favicon=favicon,
                score=item.get("score")
                if isinstance(item.get("score"), int | float)
                else None,
                authority_level=item.get("authority_level")
                if isinstance(item.get("authority_level"), int | float)
                else None,
                pics=pics,
                deeplinks=deeplinks,
            )
        )

    return results


class YuanbaoSearchClient:
    """Async client for Tencent Cloud Yuanbao Search (wsa SearchPro)."""

    def __init__(self, session: aiohttp.ClientSession | None = None) -> None:
        self._external_session = session is not None
        self._session = session
        self._rotation_index = 0
        self._rotation_lock = asyncio.Lock()
        self.detected_edition: str | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True)
            self._external_session = False
        return self._session

    async def close(self) -> None:
        """Close the internally managed aiohttp session if open."""
        if (
            not self._external_session
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()
        if not self._external_session:
            self._session = None

    async def _next_credential(
        self, credentials: list[YuanbaoCredential]
    ) -> YuanbaoCredential:
        async with self._rotation_lock:
            self._rotation_index %= len(credentials)
            cred = credentials[self._rotation_index]
            self._rotation_index = (self._rotation_index + 1) % len(credentials)
            return cred

    async def _post_once(
        self,
        *,
        url: str,
        host: str,
        canonical_uri: str,
        payload: dict[str, Any],
        credentials: list[YuanbaoCredential],
        timeout_seconds: int,
        proxy: str,
    ) -> dict[str, Any]:
        payload_bytes = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=max(5, int(timeout_seconds)))
        proxy_arg = proxy.strip() or None

        last_error: YuanbaoAPIError | None = None
        for _ in range(len(credentials)):
            cred = await self._next_credential(credentials)
            headers = build_tc3_headers(
                cred.secret_id,
                cred.secret_key,
                payload_bytes,
                host=host,
                canonical_uri=canonical_uri,
                token=cred.token,
            )
            try:
                async with session.post(
                    url,
                    data=payload_bytes,
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy_arg,
                ) as response:
                    raw_text = await response.text()
                    if response.status != 200:
                        safe_reason = redact_secrets(raw_text[:500], credentials)
                        err = YuanbaoAPIError(
                            f"Tencent Yuanbao Search HTTP {response.status}: "
                            f"{safe_reason}",
                            status_code=response.status,
                            retryable=response.status in _RETRYABLE_HTTP_STATUSES,
                        )
                        if err.retryable:
                            last_error = err
                            continue
                        raise err

                    try:
                        data = json.loads(raw_text)
                    except json.JSONDecodeError as exc:
                        raise YuanbaoAPIError(
                            "Tencent Yuanbao Search returned invalid JSON: "
                            f"{raw_text[:200]}"
                        ) from exc

                    resp_obj = data.get("Response")
                    if not isinstance(resp_obj, dict):
                        raise YuanbaoAPIError(
                            "Tencent Yuanbao Search returned unexpected "
                            "response envelope."
                        )

                    api_error = resp_obj.get("Error")
                    if isinstance(api_error, dict):
                        code = str(api_error.get("Code") or "UnknownError")
                        msg = redact_secrets(
                            str(api_error.get("Message") or "Unknown error"),
                            credentials,
                        )
                        req_id = str(resp_obj.get("RequestId") or "")
                        err = YuanbaoAPIError(
                            f"Tencent Yuanbao Search failed [{code}]: {msg}"
                            + (f" (RequestId: {req_id})" if req_id else ""),
                            code=code,
                            request_id=req_id,
                            status_code=200,
                            retryable=is_retryable_tc_error(code),
                        )
                        if err.retryable:
                            last_error = err
                            continue
                        raise err

                    return resp_obj
            except YuanbaoAPIError:
                raise
            except TimeoutError as exc:
                raise YuanbaoAPIError(
                    f"Tencent Yuanbao Search timed out after {timeout_seconds}s."
                ) from exc
            except aiohttp.ClientError as exc:
                safe_msg = redact_secrets(str(exc), credentials)
                raise YuanbaoAPIError(
                    f"Tencent Yuanbao Search network error: {safe_msg}"
                ) from exc

        if last_error is not None:
            raise last_error
        raise YuanbaoAPIError(
            "Tencent Yuanbao Search failed with all configured credentials."
        )

    async def search(
        self,
        *,
        query: str,
        credentials: list[YuanbaoCredential],
        endpoint: str = DEFAULT_ENDPOINT,
        edition: str = "auto",
        mode: int | None = None,
        cnt: int | None = None,
        industry: str | None = None,
        site: str | None = None,
        freshness: str | None = None,
        open_summary: bool = False,
        deeplinks: bool = False,
        include_pics: bool = False,
        max_snippet_chars: int = 600,
        timeout_seconds: int = 20,
        proxy: str = "",
    ) -> YuanbaoSearchResponse:
        """Execute a SearchPro query with edition-aware parameter filtering.

        When ``edition="auto"`` and the account's actual edition has not yet been
        observed, an ``InvalidParameter`` response triggered by standard/flagship-only
        parameters automatically falls back once to edition-safe parameters.
        """
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("query must not be empty.")
        if not credentials:
            raise ValueError(
                "Tencent Cloud Yuanbao Search SecretId / SecretKey is not configured."
            )

        url, host, canonical_uri = normalize_endpoint(endpoint)
        normalized_edition = (edition or "auto").strip().lower()
        if normalized_edition not in VALID_EDITIONS:
            normalized_edition = "auto"

        effective_edition = (
            self.detected_edition
            if normalized_edition == "auto" and self.detected_edition in VALID_EDITIONS
            else normalized_edition
        )

        raw_payload: dict[str, Any] = {"Query": cleaned_query}
        if mode is not None:
            if mode not in VALID_MODES:
                raise ValueError("mode must be 0, 1, or 2.")
            raw_payload["Mode"] = mode
        if cnt is not None:
            raw_payload["Cnt"] = normalize_cnt(cnt)
        if industry:
            industry_clean = industry.strip().lower()
            if industry_clean not in VALID_INDUSTRIES:
                raise ValueError(
                    f"industry must be one of {sorted(VALID_INDUSTRIES)}, "
                    f"got {industry!r}."
                )
            raw_payload["Industry"] = industry_clean
        if site:
            validated_site = validate_site(site)
            if validated_site:
                raw_payload["Site"] = validated_site
        if freshness:
            validated_freshness = validate_freshness(freshness)
            if validated_freshness:
                raw_payload["Freshness"] = validated_freshness
        if open_summary:
            raw_payload["Switch"] = "open_summary"
        if deeplinks:
            raw_payload["Deeplinks"] = True

        payload = filter_payload_for_edition(raw_payload, effective_edition)

        try:
            resp_obj = await self._post_once(
                url=url,
                host=host,
                canonical_uri=canonical_uri,
                payload=payload,
                credentials=credentials,
                timeout_seconds=timeout_seconds,
                proxy=proxy,
            )
        except YuanbaoAPIError as exc:
            # In auto mode before edition is known, downgrade gracefully if the
            # account is on standard (no Switch/Deeplinks) or lite
            # (Query/Site/Freshness only).
            if (
                normalized_edition == "auto"
                and self.detected_edition is None
                and exc.code in {"InvalidParameter", "InvalidParameterValue"}
            ):
                resp_obj = None
                fallback_tiers = []
                if any(k in payload for k in ("Switch", "Deeplinks")):
                    fallback_tiers.append("standard")
                if any(
                    k in payload
                    for k in ("Mode", "Cnt", "Industry", "Switch", "Deeplinks")
                ):
                    fallback_tiers.append("lite")

                last_fallback_err = exc
                for tier in fallback_tiers:
                    downgraded = filter_payload_for_edition(raw_payload, tier)
                    if downgraded == payload:
                        continue
                    try:
                        resp_obj = await self._post_once(
                            url=url,
                            host=host,
                            canonical_uri=canonical_uri,
                            payload=downgraded,
                            credentials=credentials,
                            timeout_seconds=timeout_seconds,
                            proxy=proxy,
                        )
                        payload = downgraded
                        break
                    except YuanbaoAPIError as retry_exc:
                        last_fallback_err = retry_exc
                if resp_obj is None:
                    raise last_fallback_err from exc
            else:
                raise

        returned_version = str(resp_obj.get("Version") or "").strip().lower()
        if returned_version in {"lite", "standard", "flagship"}:
            self.detected_edition = returned_version

        results = parse_pages(
            resp_obj.get("Pages", []),
            prefer_passage=payload.get("Switch") == "open_summary",
            max_snippet_chars=max_snippet_chars,
            include_pics=include_pics,
            include_deeplinks=bool(payload.get("Deeplinks")),
        )

        return YuanbaoSearchResponse(
            query=str(resp_obj.get("Query") or cleaned_query),
            results=results,
            version=returned_version,
            msg=str(resp_obj.get("Msg") or ""),
            request_id=str(resp_obj.get("RequestId") or ""),
        )
