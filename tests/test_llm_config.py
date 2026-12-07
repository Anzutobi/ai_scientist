"""共享 LLM 环境配置的本地文件加载测试。"""

from __future__ import annotations

import os
import http.client
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scientist_core.capabilities.llm import (LLMConfig, LLMError, _load_project_env, _post_json,
                                             config_from_env, is_configured)


class LLMConfigTest(unittest.TestCase):
    """验证 .env 不覆盖 shell 中已有值，且空模板值不会成为配置。"""

    def test_project_env_adds_only_missing_nonempty_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env_path = Path(temporary) / ".env"
            env_path.write_text(
                "SCIENTIST_LLM_API_KEY=file-key\nSCIENTIST_LLM_MODEL=\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"SCIENTIST_LLM_API_KEY": "shell-key"}, clear=True):
                _load_project_env(env_path)
                self.assertEqual(os.environ["SCIENTIST_LLM_API_KEY"], "shell-key")
                self.assertNotIn("SCIENTIST_LLM_MODEL", os.environ)

    def test_config_accepts_shared_deepseek_credentials(self) -> None:
        values = {
            "SCIENTIST_LLM_BASE_URL": "https://api.example/v1",
            "SCIENTIST_LLM_MODEL": "shared-model",
            "SCIENTIST_LLM_API_KEY": "shared-key",
        }
        with patch.dict(os.environ, values, clear=True), patch("scientist_core.capabilities.llm._load_project_env"):
            config = config_from_env()
        self.assertEqual(config, LLMConfig(
            base_url="https://api.example/v1", model="shared-model", api_key="shared-key",
            timeout=60.0, temperature=0.0, max_tokens=1024,
        ))
        self.assertTrue(is_configured(config))

    def test_uncredentialed_remote_endpoint_is_not_configured(self) -> None:
        """空模板 key 不会让检索误认为远程 Worker 可调用。"""
        config = LLMConfig("https://api.example/v1", "shared-model", "", 60, 0, 1024)
        self.assertFalse(is_configured(config))

    def test_remote_disconnect_is_normalized_for_budget_retry(self) -> None:
        """HTTP 连接中断归一化为 LLMError，交给研究预算层重试。"""
        config = LLMConfig("https://api.example/v1", "shared-model", "key", 60, 0, 1024)
        with patch("scientist_core.capabilities.llm.urlopen",
                   side_effect=http.client.RemoteDisconnected("Remote end closed connection")):
            with self.assertRaisesRegex(LLMError, "network error.*Remote end closed connection"):
                _post_json("https://api.example/v1/chat/completions", {}, config, timeout=1)


if __name__ == "__main__":
    unittest.main()
