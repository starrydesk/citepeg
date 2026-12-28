"""单元测试：验证 BYOK 非 2xx 上游错误体安全提取、脱敏与排查提示。"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend.byok_adapter import (
    BoundByokCredentials,
    ByokHttpClientAdapter,
    ByokUpstreamError,
    format_upstream_http_error_message,
    resolve_endpoint_security_policy,
)


class _DummyStreamResponse:
    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self._body = body.encode("utf-8")
        self.headers = {"content-type": "application/json"}

    async def aread(self) -> bytes:
        return self._body

    async def __aenter__(self) -> "_DummyStreamResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _DummyClient:
    def __init__(self, status_code: int, body: str) -> None:
        self._status_code = status_code
        self._body = body

    async def post(self, *args, **kwargs) -> httpx.Response:
        return httpx.Response(
            status_code=self._status_code,
            text=self._body,
            headers={"content-type": "application/json"},
        )

    def stream(self, *args, **kwargs) -> _DummyStreamResponse:
        return _DummyStreamResponse(self._status_code, self._body)


class TestByokUpstreamErrorBody(unittest.TestCase):
    def test_format_404_model_not_open_json(self) -> None:
        secret = "sk-test-secret-1234567890abcdef"
        body = json.dumps(
            {
                "error": {
                    "code": "ModelNotOpen",
                    "message": f"账户未开通该模型 ep-20261228-xyz (key={secret})",
                }
            },
            ensure_ascii=False,
        )
        msg = format_upstream_http_error_message(404, body, api_key=secret)
        self.assertIn("模型服务返回错误状态 (HTTP 404) [ModelNotOpen]:", msg)
        self.assertIn("账户未开通该模型 ep-20261228-xyz", msg)
        self.assertIn("请检查控制台是否已开通该模型或 Endpoint ID 是否正确", msg)
        self.assertNotIn(secret, msg)

    def test_format_top_level_code_message_json(self) -> None:
        body = json.dumps(
            {"code": "InvalidEndpoint", "message": "Endpoint not found"},
            ensure_ascii=False,
        )
        msg = format_upstream_http_error_message(400, body)
        self.assertEqual(msg, "模型服务返回错误状态 (HTTP 400) [InvalidEndpoint]: Endpoint not found")

    def test_format_non_json_truncated_and_redacted(self) -> None:
        secret = "sk-plain-body-secret-9876543210"
        raw = f"Bad Gateway with token {secret} " + ("x" * 260)
        msg = format_upstream_http_error_message(502, raw, api_key=secret)
        self.assertTrue(msg.startswith("模型服务返回错误状态 (HTTP 502): "))
        self.assertNotIn(secret, msg)
        self.assertLessEqual(len(msg), len("模型服务返回错误状态 (HTTP 502): ") + 220)

    def test_format_empty_body(self) -> None:
        self.assertEqual(
            format_upstream_http_error_message(500, "   "),
            "模型服务返回错误状态 (HTTP 500)",
        )

    def test_connectivity_test_surfaces_404_model_not_open_without_secret(self) -> None:
        secret = "sk-live-super-secret-000011112222"
        body = json.dumps(
            {
                "error": {
                    "code": "ModelNotOpen",
                    "message": f"Model is not open for this account. Authorization: Bearer {secret}",
                }
            }
        )
        creds = BoundByokCredentials(
            base_url="https://api.example.com/v1",
            target_url="https://api.example.com/v1/chat/completions",
            model="doubao-test-model",
            api_key=secret,
            policy=resolve_endpoint_security_policy(
                "https://api.example.com/v1",
                append_chat_completions=True,
            ),
        )
        http = ByokHttpClientAdapter()
        with patch.object(http, "select_client_for_policy", return_value=_DummyClient(404, body)):
            with self.assertRaises(ByokUpstreamError) as ctx:
                asyncio.run(http.test_chat_connectivity(creds, timeout_sec=1.0))

        err = ctx.exception
        self.assertEqual(err.status_code, 404)
        self.assertEqual(err.code, "upstream_http_404")
        self.assertIn("模型服务返回错误状态 (HTTP 404) [ModelNotOpen]:", err.message)
        self.assertIn("请检查控制台是否已开通该模型或 Endpoint ID 是否正确", err.message)
        self.assertNotIn(secret, err.message)

    def test_stream_surfaces_404_model_not_open_without_secret(self) -> None:
        secret = "sk-stream-secret-aaaabbbbccccdddd"
        body = json.dumps(
            {
                "error": {
                    "code": "ModelNotOpen",
                    "message": f"Account has not opened this model ({secret})",
                }
            }
        )
        creds = BoundByokCredentials(
            base_url="https://api.example.com/v1",
            target_url="https://api.example.com/v1/chat/completions",
            model="doubao-test-model",
            api_key=secret,
            policy=resolve_endpoint_security_policy(
                "https://api.example.com/v1",
                append_chat_completions=True,
            ),
        )
        http = ByokHttpClientAdapter()

        async def _consume() -> None:
            async for _ in http.stream_chat_completions(
                creds=creds,
                messages=[{"role": "user", "content": "hi"}],
                timeout_sec=1.0,
            ):
                pass

        with patch.object(http, "select_client_for_policy", return_value=_DummyClient(404, body)):
            with self.assertRaises(ByokUpstreamError) as ctx:
                asyncio.run(_consume())

        err = ctx.exception
        self.assertEqual(err.status_code, 404)
        self.assertIn("[ModelNotOpen]", err.message)
        self.assertIn("请检查控制台是否已开通该模型或 Endpoint ID 是否正确", err.message)
        self.assertNotIn(secret, err.message)


if __name__ == "__main__":
    unittest.main()
