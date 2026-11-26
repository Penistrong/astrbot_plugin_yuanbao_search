"""Unit tests for the Tencent Cloud Yuanbao Search API client."""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
from pathlib import Path
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from client import (  # noqa: E402
    YuanbaoAPIError,
    YuanbaoCredential,
    YuanbaoSearchClient,
    build_tc3_headers,
    filter_payload_for_edition,
    normalize_cnt,
    normalize_endpoint,
    parse_pages,
    redact_secrets,
    validate_freshness,
    validate_site,
)


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any] | str) -> None:
        self.status = status
        self._text = (
            body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        )

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def post(self, url, *, data=None, headers=None, timeout=None, proxy=None):
        self.calls.append(
            {
                "url": url,
                "data": data,
                "headers": dict(headers or {}),
                "timeout": timeout,
                "proxy": proxy,
            }
        )
        assert self._responses, "Unexpected extra HTTP call"
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True


def test_build_tc3_headers_matches_tencent_v3_spec():
    payload = {"Query": "人工智能发展现状"}
    payload_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    ts = 1740562620  # 2025-02-26T09:37:00Z
    headers = build_tc3_headers(
        "AKIDexample12345678",
        "SecretKeyExampleXYZ",
        payload_bytes,
        host="wsa.tencentcloudapi.com",
        token="sts-temp-token",
        timestamp=ts,
    )

    assert headers["Host"] == "wsa.tencentcloudapi.com"
    assert headers["X-TC-Action"] == "SearchPro"
    assert headers["X-TC-Version"] == "2025-05-08"
    assert headers["X-TC-Timestamp"] == str(ts)
    assert headers["X-TC-Token"] == "sts-temp-token"
    assert "X-TC-Region" not in headers

    # Independently recompute expected TC3 signature
    hashed_payload = hashlib.sha256(payload_bytes).hexdigest()
    canonical_request = (
        "POST\n/\n\n"
        "content-type:application/json; charset=utf-8\n"
        "host:wsa.tencentcloudapi.com\n"
        "x-tc-action:searchpro\n\n"
        "content-type;host;x-tc-action\n"
        f"{hashed_payload}"
    )
    string_to_sign = (
        f"TC3-HMAC-SHA256\n{ts}\n2025-02-26/wsa/tc3_request\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    k_date = hmac.new(b"TC3SecretKeyExampleXYZ", b"2025-02-26", hashlib.sha256).digest()
    k_service = hmac.new(k_date, b"wsa", hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"tc3_request", hashlib.sha256).digest()
    expected_sig = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    assert headers["Authorization"] == (
        "TC3-HMAC-SHA256 "
        "Credential=AKIDexample12345678/2025-02-26/wsa/tc3_request, "
        "SignedHeaders=content-type;host;x-tc-action, "
        f"Signature={expected_sig}"
    )


def test_normalize_endpoint_and_cnt():
    assert normalize_endpoint("") == (
        "https://wsa.tencentcloudapi.com/",
        "wsa.tencentcloudapi.com",
        "/",
    )
    assert normalize_endpoint("https://wsa.tencentcloudapi.com") == (
        "https://wsa.tencentcloudapi.com/",
        "wsa.tencentcloudapi.com",
        "/",
    )
    with pytest.raises(ValueError):
        normalize_endpoint("ftp://wsa.tencentcloudapi.com")

    assert normalize_cnt(1) == 10
    assert normalize_cnt(10) == 10
    assert normalize_cnt(11) == 20
    assert normalize_cnt(35) == 40
    assert normalize_cnt(99) == 50


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("d", "d"),
        ("d7", "d7"),
        ("d30", "d30"),
        ("m3", "m3"),
        ("y5", "y5"),
        ("2026-08-20", "2026-08-20"),
        ("2026-08-20,2026-08-30", "2026-08-20,2026-08-30"),
    ],
)
def test_validate_freshness_valid(raw, expected):
    assert validate_freshness(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "d0",
        "d31",
        "m13",
        "y6",
        "w2",
        "1969-12-31",
        "2026-08-30,2026-08-20",
        "2026-02-30",
    ],
)
def test_validate_freshness_invalid(bad):
    with pytest.raises(ValueError):
        validate_freshness(bad)


def test_validate_site():
    assert validate_site("ZhiHu.com") == "zhihu.com"
    assert validate_site("exclude:qq.com|sohu.com") == "exclude:qq.com|sohu.com"
    with pytest.raises(ValueError):
        validate_site("exclude:a.com|b.com|c.com|d.com|e.com|f.com")
    with pytest.raises(ValueError):
        validate_site("not a domain")


def test_filter_payload_for_edition():
    full = {
        "Query": "hello",
        "Mode": 2,
        "Cnt": 20,
        "Industry": "news",
        "Site": "qq.com",
        "Freshness": "d7",
        "Switch": "open_summary",
        "Deeplinks": True,
    }
    assert filter_payload_for_edition(full, "lite") == {
        "Query": "hello",
        "Site": "qq.com",
        "Freshness": "d7",
    }
    assert filter_payload_for_edition(full, "standard") == {
        "Query": "hello",
        "Mode": 2,
        "Cnt": 20,
        "Industry": "news",
        "Site": "qq.com",
        "Freshness": "d7",
    }
    assert filter_payload_for_edition(full, "flagship") == full


def test_parse_pages_official_example_and_open_summary():
    page_json = json.dumps(
        {
            "title": "人工智能创新加速我国产业转型升级",
            "url": "https://www.cac.gov.cn/2025-02/26/c_1742272852299173.htm",
            "date": "2025/02/26 09:37:00",
            "passage": "模型提炼摘要内容",
            "content": "动态网页摘要内容" * 20,
            "site": "中国网信网",
            "favicon": "https://cdn-yb.icon.qq.com/zuowei_dir/www_cac_gov_cn.ico",
            "score": 0.85,
            "authority_level": 5,
            "pics": [
                {"caption": "配图1", "origin_url": "https://example.com/1.jpg"},
            ],
            "deeplinks": [
                {"title": "子链1", "url": "https://example.com/sub"},
            ],
        },
        ensure_ascii=False,
    )

    default_res = parse_pages(
        [page_json, "not-valid-json"],
        prefer_passage=False,
        max_snippet_chars=50,
        include_pics=True,
        include_deeplinks=True,
    )
    assert len(default_res) == 1
    assert default_res[0].title == "人工智能创新加速我国产业转型升级"
    assert default_res[0].snippet.startswith("动态网页摘要内容")
    assert default_res[0].snippet.endswith("...")
    assert default_res[0].pics == [
        {"caption": "配图1", "origin_url": "https://example.com/1.jpg"}
    ]
    assert default_res[0].deeplinks == [
        {"title": "子链1", "url": "https://example.com/sub"}
    ]

    summary_res = parse_pages([page_json], prefer_passage=True)
    assert summary_res[0].snippet == "模型提炼摘要内容"
    assert summary_res[0].pics is None
    assert summary_res[0].deeplinks is None


@pytest.mark.asyncio
async def test_client_multi_credential_failover_and_redaction():
    cred1 = YuanbaoCredential("AKID_FIRST_SECRET_1111", "KEY_FIRST_SECRET_1111")
    cred2 = YuanbaoCredential("AKID_SECOND_SECRET_2222", "KEY_SECOND_SECRET_2222")
    session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "Response": {
                        "Error": {
                            "Code": "RequestLimitExceeded",
                            "Message": "rate limit for AKID_FIRST_SECRET_1111",
                        },
                        "RequestId": "req-1",
                    }
                },
            ),
            _FakeResponse(
                200,
                {
                    "Response": {
                        "Query": "AstrBot",
                        "Version": "standard",
                        "RequestId": "req-2",
                        "Pages": [
                            json.dumps(
                                {
                                    "title": "AstrBot Docs",
                                    "url": "https://docs.astrbot.app",
                                    "content": "AstrBot documentation",
                                }
                            )
                        ],
                    }
                },
            ),
        ]
    )
    client = YuanbaoSearchClient(session=session)
    resp = await client.search(
        query="AstrBot",
        credentials=[cred1, cred2],
        mode=2,
        cnt=10,
    )

    assert len(session.calls) == 2
    assert "AKID_FIRST_SECRET_1111" in session.calls[0]["headers"]["Authorization"]
    assert "AKID_SECOND_SECRET_2222" in session.calls[1]["headers"]["Authorization"]
    assert resp.version == "standard"
    assert client.detected_edition == "standard"
    assert resp.request_id == "req-2"
    assert len(resp.results) == 1
    assert resp.results[0].url == "https://docs.astrbot.app"

    assert "[REDACTED]" in redact_secrets(
        "failed AKID_FIRST_SECRET_1111 / KEY_FIRST_SECRET_1111", [cred1]
    )
    assert "KEY_FIRST_SECRET_1111" not in redact_secrets(
        "failed KEY_FIRST_SECRET_1111", [cred1]
    )


@pytest.mark.asyncio
async def test_client_auto_edition_downgrades_to_lite_on_invalid_parameter():
    cred = YuanbaoCredential("AKID_TEST_12345678", "SECRET_KEY_12345678")
    session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "Response": {
                        "Error": {
                            "Code": "InvalidParameter",
                            "Message": "lite edition does not support Mode/Cnt",
                        },
                        "RequestId": "req-err",
                    }
                },
            ),
            _FakeResponse(
                200,
                {
                    "Response": {
                        "Query": "天气",
                        "Version": "lite",
                        "RequestId": "req-ok",
                        "Pages": [
                            json.dumps(
                                {
                                    "title": "北京天气",
                                    "url": "https://weather.example.com",
                                    "passage": "晴 20℃",
                                }
                            )
                        ],
                    }
                },
            ),
        ]
    )
    client = YuanbaoSearchClient(session=session)
    resp = await client.search(
        query="天气",
        credentials=[cred],
        edition="auto",
        mode=2,
        cnt=10,
        freshness="d3",
    )

    assert len(session.calls) == 2
    first_body = json.loads(session.calls[0]["data"].decode("utf-8"))
    second_body = json.loads(session.calls[1]["data"].decode("utf-8"))
    assert "Mode" in first_body and "Cnt" in first_body
    assert second_body == {"Query": "天气", "Freshness": "d3"}
    assert resp.version == "lite"
    assert client.detected_edition == "lite"


@pytest.mark.asyncio
async def test_client_non_retryable_error_fails_fast():
    cred1 = YuanbaoCredential("AKID_111122223333", "SECRET_111122223333")
    cred2 = YuanbaoCredential("AKID_444455556666", "SECRET_444455556666")
    session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "Response": {
                        "Error": {
                            "Code": "InternalError",
                            "Message": "upstream error",
                        },
                        "RequestId": "req-500",
                    }
                },
            )
        ]
    )
    client = YuanbaoSearchClient(session=session)
    with pytest.raises(YuanbaoAPIError) as exc_info:
        await client.search(
            query="test",
            credentials=[cred1, cred2],
            edition="lite",
        )
    assert exc_info.value.code == "InternalError"
    assert len(session.calls) == 1
