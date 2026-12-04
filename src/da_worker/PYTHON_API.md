# Python API

`da_worker` can be embedded directly in a Python program or notebook. The
worker owns one generator/executor attempt, review, and final artifact writes.

## Production flow

```python
from pathlib import Path

import da_worker as dw

skills_dir = Path(dw.__file__).resolve().parent / "skills"
skills = dw.discover_skills(skills_dir)

request = dw.RunRequest(
    question="Summarize the dataset.",
    dataset=Path("data/example.csv"),
    workspace=Path("runs/example"),
)
prepared = dw.prepare_workspace(request)

executor = dw.DispatchingExecutor(
    dw.PythonExecutor(timeout_seconds=request.timeout_seconds),
    dw.SkillExecutor(
        skills,
        timeout_seconds=request.timeout_seconds,
    ),
)
worker = dw.DataAnalysisWorker(
    generator=dw.DeepSeekGenerator(
        dw.DeepSeekFlashClient(dw.DeepSeekConfig.from_env())
    ),
    executor=executor,
)

result = worker.run(request, prepared, skills)
if result.status is dw.RunStatus.COMPLETED:
    print(result.answer_path.read_text(encoding="utf-8"))
else:
    print(result.error)
```

The production client reads `DEEPSEEK_API_KEY` from the process environment or
the repository `.env`. A completed run writes:

```text
workspace/
├── input.json
├── data/
├── executions/
├── history.jsonl
├── answer.md
└── run.json
```

Failed generator/action-limit runs still write `run.json` and `history.jsonl`,
but do not write `answer.md`. A reviewer rejection also omits `answer.md`.

## Offline scripted model

`DeepSeekGenerator` accepts any object implementing the `LLMClient` protocol.
This allows deterministic tests and local experiments without an API request.

```python
import json

import da_worker as dw


class ScriptedLLM:
    def __init__(self, actions):
        self.actions = iter(actions)

    def complete_json(self, messages):
        data = next(self.actions)
        return dw.LLMResponse(
            data=data,
            content=json.dumps(data),
            model="scripted",
            finish_reason="stop",
        )


llm = ScriptedLLM([
    {
        "plan": "Summarize the CSV.",
        "action": "run_skill",
        "tool": "summarize_csv",
        "arguments": {"path": "data/example.csv"},
    },
    {
        "plan": "Write an analysis artifact.",
        "action": "run_python",
        "code": "open('analysis.txt', 'w').write('complete')",
    },
    {
        "plan": "Answer.",
        "action": "answer",
        "answer": "# Result\n\nThe analysis completed.",
    },
])
```

Pass `dw.DeepSeekGenerator(llm)` to `DataAnalysisWorker`. Every execution uses
the real local workspace and executors.

## Extension points

The worker accepts structural implementations of these public protocols:

- `Generator.next_action(...)` chooses a validated action.
- `Executor.execute(action, workspace=...)` executes code or a skill tool.
- `Reviewer.review(...)` accepts or rejects the final candidate.

For example, a custom reviewer can inject a validation step:

```python
class MinimumLengthReviewer:
    def review(self, *, answer, **context):
        accepted = len(answer.answer) >= 50
        return da_worker.ReviewResult(
            accepted=accepted,
            feedback="" if accepted else "Answer is too short.",
        )


worker = da_worker.DataAnalysisWorker(
    generator=generator,
    executor=executor,
    reviewer=MinimumLengthReviewer(),
)
```

Injecting a custom `Generator` is useful for deterministic benchmarks.
Injecting a custom `Executor` is useful for adding isolated tool backends.
Reviewer-driven retries are not implemented: a rejection terminates the
current attempt as `RunStatus.FAILED`.

## Error handling

- Execution failures with an `ExecutionResult` are fed back to the generator.
- Invalid model actions are recoverable history events until the action limit.
- LLM or prompt failures produce a failed run.
- Configuration, skill-discovery, workspace, execution setup, and artifact
  write failures raise explicit exception types.
- The worker uses process-level execution only; it is not an OS security
  sandbox.
