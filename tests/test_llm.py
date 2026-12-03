# -*- coding: utf-8 -*-
"""OpenAI 兼容 LLM 客户端：API key、key 文件和请求头。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities import llm  # noqa: E402


class _FakeHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.server.payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.auth = self.headers.get("Authorization")
        body = json.dumps(
            {"choices": [{"message": {"content": json.dumps({"ok": True})}}]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *args: object) -> None:
        return


class LLMConfigTest(unittest.TestCase):
    def test_direct_key_wins_over_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "key.txt"
            path.write_text("file-key\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "SCIENTIST_LLM_BASE_URL": "https://example.test/v1",
                    "SCIENTIST_LLM_MODEL": "test-model",
                    "SCIENTIST_LLM_API_KEY": "direct-key",
                    "SCIENTIST_LLM_API_KEY_FILE": str(path),
                },
                clear=True,
            ):
                cfg = llm.config_from_env()
        self.assertEqual(cfg.api_key, "direct-key")
        self.assertTrue(llm.is_configured(cfg))

    def test_key_file_is_used_when_direct_key_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "key.txt"
            path.write_text("file-key\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "SCIENTIST_LLM_BASE_URL": "https://example.test/v1",
                    "SCIENTIST_LLM_MODEL": "test-model",
                    "SCIENTIST_LLM_API_KEY_FILE": str(path),
                },
                clear=True,
            ):
                cfg = llm.config_from_env()
        self.assertEqual(cfg.api_key, "file-key")

    def test_missing_key_file_is_not_configured(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "SCIENTIST_LLM_BASE_URL": "https://example.test/v1",
                "SCIENTIST_LLM_MODEL": "test-model",
                "SCIENTIST_LLM_API_KEY_FILE": "C:/does/not/exist.txt",
            },
            clear=True,
        ):
            cfg = llm.config_from_env()
        self.assertEqual(cfg.api_key, "")
        self.assertTrue(llm.is_configured(cfg))


class LLMRequestTest(unittest.TestCase):
    def test_chat_json_sends_bearer_and_parses_object(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = llm.LLMConfig(
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                model="test-model",
                api_key="secret-key",
                timeout=5.0,
                temperature=0.0,
                max_tokens=64,
            )
            result = llm.chat_json(
                [{"role": "user", "content": "hello"}], cfg=cfg, enable_thinking=False
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result, {"ok": True})
        self.assertEqual(server.auth, "Bearer secret-key")
        self.assertEqual(server.payload["model"], "test-model")
        self.assertEqual(server.payload["response_format"], {"type": "json_object"})
        self.assertEqual(server.payload["chat_template_kwargs"], {"enable_thinking": False})

    def test_chat_json_forwards_max_tokens(self) -> None:
        cfg = llm.LLMConfig(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key="k",
            timeout=5.0,
            temperature=0.0,
            max_tokens=1024,
        )
        fake = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        with mock.patch.object(llm, "_post_json", return_value=fake) as post:
            llm.chat_json(
                [{"role": "user", "content": "hi"}],
                cfg=cfg,
                enable_thinking=False,
                max_tokens=4096,
            )
        payload = post.call_args.args[1]
        self.assertEqual(payload["max_tokens"], 4096)

    def test_remote_url_does_not_send_chat_template_kwargs(self) -> None:
        # DeepSeek 等远程服务不认识 enable_thinking，会返回错乱的 JSON。
        cfg = llm.LLMConfig(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key="k",
            timeout=5.0,
            temperature=0.0,
            max_tokens=64,
        )
        fake = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        with mock.patch.object(llm, "_post_json", return_value=fake) as post:
            text = llm.chat(
                [{"role": "user", "content": "hi"}],
                cfg=cfg,
                json_mode=True,
                enable_thinking=False,
            )
        payload = post.call_args.args[1]
        self.assertEqual(text, '{"ok": true}')
        self.assertNotIn("chat_template_kwargs", payload)
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_local_url_still_sends_chat_template_kwargs(self) -> None:
        self.assertTrue(llm._is_local_url("http://127.0.0.1:8080/v1"))
        self.assertTrue(llm._is_local_url("http://localhost:11434/v1"))
        self.assertFalse(llm._is_local_url("https://api.deepseek.com/v1"))
        self.assertFalse(llm._is_local_url(""))


if __name__ == "__main__":
    unittest.main()
