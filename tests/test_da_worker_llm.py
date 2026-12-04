"""DeepSeek client tests using an injected SDK fake."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from da_worker import DeepSeekConfig, DeepSeekFlashClient, LLMError, LLMResponse


class FakeCompletions:
    def __init__(self, response: Any = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


class FakeSdk:
    def __init__(self, response: Any = None, error: Exception | None = None):
        self.completions = FakeCompletions(response, error)
        self.chat = SimpleNamespace(completions=self.completions)


class SequenceCompletions:
    def __init__(self, responses: list[Any]):
        self.responses = iter(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return next(self.responses)


class SequenceSdk:
    def __init__(self, responses: list[Any]):
        self.completions = SequenceCompletions(responses)
        self.chat = SimpleNamespace(completions=self.completions)


def response_with(
    content: Any = '{"action": "answer"}',
    model: Any = "deepseek-flash",
) -> SimpleNamespace:
    return SimpleNamespace(
        id="completion-123",
        model=model,
        usage=SimpleNamespace(
            prompt_tokens=10, completion_tokens=5, total_tokens=15
        ),
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=content),
            )
        ],
    )


class DeepSeekFlashClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = DeepSeekConfig(api_key="sk-unit-test-secret")
        self.messages = [
            {"role": "system", "content": "Return JSON."},
            {"role": "user", "content": "Choose an action."},
        ]

    def test_complete_json_returns_data_and_metadata(self) -> None:
        sdk = FakeSdk(response_with('{"answer": "ok"}'))
        client = DeepSeekFlashClient(self.config, sdk_client=sdk)

        result = client.complete_json(self.messages)

        self.assertIsInstance(result, LLMResponse)
        self.assertEqual(result.data, {"answer": "ok"})
        self.assertEqual(result.model, "deepseek-flash")
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(result.usage["total_tokens"], 15)
        self.assertEqual(result.request_id, "completion-123")

    def test_request_uses_designated_model_and_thinking(self) -> None:
        sdk = FakeSdk(response_with())
        client = DeepSeekFlashClient(self.config, sdk_client=sdk)

        client.complete_json(self.messages)

        request = sdk.completions.calls[0]
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertEqual(request["messages"], self.messages)
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["reasoning_effort"], "high")
        self.assertEqual(
            request["extra_body"], {"thinking": {"type": "enabled"}}
        )
        self.assertFalse(request["stream"])

    def test_malformed_json_fails(self) -> None:
        client = DeepSeekFlashClient(
            self.config, sdk_client=FakeSdk(response_with("not json"))
        )
        with self.assertRaises(LLMError) as raised:
            client.complete_json(self.messages)
        self.assertIn("after retry", str(raised.exception))

    def test_non_object_json_fails(self) -> None:
        client = DeepSeekFlashClient(
            self.config, sdk_client=FakeSdk(response_with('["not", "object"]'))
        )
        with self.assertRaises(LLMError):
            client.complete_json(self.messages)

    def test_empty_choices_or_content_fails(self) -> None:
        empty_choices = SimpleNamespace(choices=[])
        blank_content = response_with("   ")
        for response in (empty_choices, blank_content):
            with self.subTest(response=response):
                client = DeepSeekFlashClient(
                    self.config, sdk_client=FakeSdk(response)
                )
                with self.assertRaises(LLMError):
                    client.complete_json(self.messages)

    def test_fenced_json_is_accepted(self) -> None:
        client = DeepSeekFlashClient(
            self.config,
            sdk_client=FakeSdk(
                response_with('```json\n{"action": "answer"}\n```')
            ),
        )

        result = client.complete_json(self.messages)

        self.assertEqual(result.data, {"action": "answer"})

    def test_json_with_surrounding_prose_is_accepted(self) -> None:
        client = DeepSeekFlashClient(
            self.config,
            sdk_client=FakeSdk(
                response_with(
                    'I will inspect the data.\n{"action": "run_python"}\n'
                )
            ),
        )

        result = client.complete_json(self.messages)

        self.assertEqual(result.data, {"action": "run_python"})

    def test_malformed_json_is_retried_once(self) -> None:
        sdk = SequenceSdk(
            [
                response_with("not json"),
                response_with('{"action": "answer"}'),
            ]
        )
        client = DeepSeekFlashClient(self.config, sdk_client=sdk)

        result = client.complete_json(self.messages)

        self.assertEqual(result.data, {"action": "answer"})
        self.assertEqual(len(sdk.completions.calls), 2)
        retry_messages = sdk.completions.calls[1]["messages"]
        self.assertEqual(retry_messages[:2], self.messages)
        self.assertEqual(retry_messages[2]["role"], "assistant")
        self.assertEqual(retry_messages[2]["content"], "not json")
        self.assertEqual(retry_messages[3]["role"], "user")

    def test_sdk_exception_is_redacted(self) -> None:
        error = RuntimeError(
            f"authorization failed for {self.config.api_key}"
        )
        client = DeepSeekFlashClient(
            self.config, sdk_client=FakeSdk(error=error)
        )
        with self.assertRaises(LLMError) as raised:
            client.complete_json(self.messages)
        self.assertNotIn(self.config.api_key, str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))

    def test_invalid_messages_are_rejected_before_sdk_call(self) -> None:
        sdk = FakeSdk(response_with())
        client = DeepSeekFlashClient(self.config, sdk_client=sdk)
        invalid = (
            [],
            [{"role": "", "content": "x"}],
            [{"role": "user", "content": ""}],
            [{"role": "user"}],
        )
        for messages in invalid:
            with self.subTest(messages=messages), self.assertRaises(LLMError):
                client.complete_json(messages)
        self.assertEqual(sdk.completions.calls, [])


if __name__ == "__main__":
    unittest.main()
