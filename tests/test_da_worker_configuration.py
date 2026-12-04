"""Configuration tests for the DeepSeek Flash integration."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from da_worker import (
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    ConfigurationError,
    DeepSeekConfig,
)


class DeepSeekConfigTests(unittest.TestCase):
    def test_explicit_env_file_and_production_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {}, clear=True
        ):
            env_file = Path(temp) / ".env"
            env_file.write_text(
                "DEEPSEEK_API_KEY='from-file'\n", encoding="utf-8"
            )
            config = DeepSeekConfig.from_env(env_file)

        self.assertEqual(config.api_key, "from-file")
        self.assertEqual(config.base_url, DEEPSEEK_BASE_URL)
        self.assertEqual(config.model, DEEPSEEK_MODEL)
        self.assertTrue(config.thinking)
        self.assertEqual(config.reasoning_effort, "high")
        self.assertEqual(config.timeout_seconds, 60.0)

    def test_process_environment_overrides_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": "from-process"}, clear=True
        ):
            env_file = Path(temp) / ".env"
            env_file.write_text("DEEPSEEK_API_KEY=from-file\n", encoding="utf-8")
            config = DeepSeekConfig.from_env(env_file)
        self.assertEqual(config.api_key, "from-process")

    def test_empty_process_value_overrides_valid_file_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": ""}, clear=True
        ):
            env_file = Path(temp) / ".env"
            env_file.write_text("DEEPSEEK_API_KEY=from-file\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                DeepSeekConfig.from_env(env_file)

    def test_discovers_dotenv_by_walking_up(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {}, clear=True
        ):
            root = Path(temp)
            nested = root / "a" / "b"
            nested.mkdir(parents=True)
            (root / ".env").write_text(
                "DEEPSEEK_API_KEY=discovered\n", encoding="utf-8"
            )
            with patch("da_worker.configuration.Path.cwd", return_value=nested):
                config = DeepSeekConfig.from_env()
        self.assertEqual(config.api_key, "discovered")

    def test_explicit_env_override_variable(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ,
            {
                "DA_WORKER_ENV_FILE": str(Path(temp) / "missing.env"),
                "DEEPSEEK_API_KEY": "process-key",
            },
            clear=True,
        ):
            config = DeepSeekConfig.from_env()
        self.assertEqual(config.api_key, "process-key")

    def test_env_override_variable_selects_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ,
            {"DA_WORKER_ENV_FILE": str(Path(temp) / "custom.env")},
            clear=True,
        ):
            env_file = Path(temp) / "custom.env"
            env_file.write_text("DEEPSEEK_API_KEY=custom-file\n", encoding="utf-8")
            config = DeepSeekConfig.from_env()
        self.assertEqual(config.api_key, "custom-file")

    def test_missing_blank_and_invalid_files_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {}, clear=True
        ):
            root = Path(temp)
            with self.assertRaises(ConfigurationError):
                DeepSeekConfig.from_env(root / "missing.env")

            blank = root / ".env"
            blank.write_text("DEEPSEEK_API_KEY=\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                DeepSeekConfig.from_env(blank)

    def test_public_metadata_and_repr_redact_secret(self) -> None:
        secret = "sk-test-never-print"
        config = DeepSeekConfig(api_key=secret)
        public = config.to_public_dict()
        self.assertNotIn(secret, repr(config))
        self.assertNotIn(secret, repr(public))
        self.assertTrue(public["api_key_configured"])
        self.assertNotIn("api_key", public)

    def test_invalid_configuration_values(self) -> None:
        cases = (
            {"api_key": ""},
            {"api_key": "key", "base_url": ""},
            {"api_key": "key", "model": ""},
            {"api_key": "key", "thinking": "yes"},
            {"api_key": "key", "reasoning_effort": "medium"},
            {"api_key": "key", "timeout_seconds": 0},
            {"api_key": "key", "timeout_seconds": float("inf")},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(
                ConfigurationError
            ):
                DeepSeekConfig(**kwargs)


if __name__ == "__main__":
    unittest.main()
