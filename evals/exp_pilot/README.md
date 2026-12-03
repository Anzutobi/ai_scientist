# EXP controlled pilot

This is the first controlled test of using OpenCode as the EXP executor with
the local `ling/ling-3.0-tiny` model.

## What is fixed

| File | Role |
|---|---|
| `task.yaml` | Small task and budget |
| `plan/protocol.json` | Frozen protocol (`rev-1`) |
| `plan/plan.sha1` | SHA-1 of the protocol |
| `data/synthetic.csv` | Fixed 300-row dataset with a real SHA-256 |
| `experiment/run_experiment.py` | Fixed implementation; the agent must not edit it |
| `run.schema.json` | Copy of the run manifest schema |
| `opencode.json` | Dedicated `scientist-exp` agent and permissions |

The agent's only allowed write area is `experiment/`. It can run only:

```text
py experiment/run_experiment.py *
```

It cannot use other shell commands, network, subagents, or files outside this
directory.

## Run

Start Ling in a **separate terminal**, CPU-only, with one slot and a small
context. This explicitly disables GPU offload so the integrated AMD GPU is not
used by llama.cpp:

```powershell
cd C:\Users\Ferro\Desktop\毕业设计\ai_scientist
powershell -ExecutionPolicy Bypass -File evals/exp_pilot/start_ling_cpu.ps1
```

Then run the pilot from another terminal:

```powershell
py evals/exp_pilot/run_pilot.py --trials 1 --timeout 180
```

When finished, stop the model server:

```powershell
powershell -ExecutionPolicy Bypass -File evals/exp_pilot/stop_ling.ps1
```

`start_ling_cpu.ps1` uses:

```text
--device none -ngl 0     # no GPU offload
--parallel 1             # one server slot
-c 12288                 # small context
-t 4                     # half the CPU threads
```

The pilot refuses to start unless:

- at least 6 GB free RAM is available;
- `http://127.0.0.1:8080/v1` is already serving;
- the stage timeout is bounded (default 180s).

Preview the prompt and preflight without starting a model run:

```powershell
py evals/exp_pilot/run_pilot.py --dry-run
```

## Remote OpenAI-compatible API

If a hosted model is available, use the same key for PLAN and the EXP pilot. Do
not put the key in a tracked file; set it in the terminal that runs the pilot:

```powershell
# EXP OpenCode pilot（opencode.json 已写死 DeepSeek baseURL 与 deepseek-flash）
$env:SCIENTIST_LLM_API_KEY = "<your-key>"
py evals/exp_pilot/run_pilot.py --model scientist-remote/chat --trials 1

# PLAN direct LLM 需要完整三件套
$env:SCIENTIST_LLM_BASE_URL = "https://api.deepseek.com/v1"
$env:SCIENTIST_LLM_MODEL    = "deepseek-chat"
# 或者避免把 key 写进 shell 历史：
# $env:SCIENTIST_LLM_API_KEY_FILE = "C:\path\to\scientist.key"
py -m scientist_core run --run <run_dir>
```

`opencode.json` defines the provider (verified working 2026-12-02):

```text
provider id: scientist-remote
model id:    chat
upstream id: deepseek-flash   (literal; {env:...} is not interpolated here)
base URL:    https://api.deepseek.com/v1   (literal; same reason)
API key:     {env:SCIENTIST_LLM_API_KEY}   (resolved by --standalone)
```

Important: `opencode run` must use `--standalone` (the adapter now passes it by
default, disable with `SCIENTIST_OPENCODE_STANDALONE=0`). The shared background
server does not inherit the shell's environment variables, so the API key would
be missing and every request returns 401.

`available_memory_gb` and the local llama-server check are skipped when the
selected model is not `ling/*`, so remote mode does not start or need the local
model process.

## Error analysis (DIAG)

After the EXP trial has produced `experiment/raw/` and `manifest.json`, run the
deterministic DIAG stage on the same directory:

```powershell
py evals/exp_pilot/run_diag.py
```

It writes `analysis/report.md`, `stats.json`, `issues.jsonl`, `cases.jsonl`
(bad/good examples), `factors.jsonl` (factors + proposal-only feedback) and an
empty `confirmations.md` (never overwrites a human-edited one).

### One-command acceptance check

```powershell
py evals/exp_pilot/verify_diag.py
py evals/exp_pilot/verify_diag.py --llm   # also test the optional LLM narration
```

It copies the pilot inputs to a temporary run and checks 10 items (11 with
`--llm`):

```text
[ok] verdict           PASS (15 gates)
[ok] artifacts         report/stats/issues/cases/factors/confirmations
[ok] schemas           issue/case/factor rows are valid
[ok] cases             bad=3, good=3
[ok] factors/feedback  exploratory, proposed-only, has controls
[ok] frozen inputs     experiment/ and plan/ bytes unchanged
[ok] confirmations     human edit preserved
[ok] negative result   scientific=negative, retryable=false, needs_rerun=false
```

### Checking the content by hand

| File | What to verify |
|---|---|
| `analysis/report.md` | sections 1–10 exist: quality → descriptive → assumptions → test → sensitivity → cases → factors → feedback → issues → notes |
| `analysis/stats.json` | `completeness.ok`, `assumptions[0].fallback` when n<2 or zero variance, `hypotheses[].ci95/p_value/outcome`, `sensitivity.stable`, `narrative.used` |
| `analysis/cases.jsonl` | each row has `kind=bad/good`, resolvable `source`, reproducible `selection_rule`, non-empty `evidence`, `exploratory=true` |
| `analysis/factors.jsonl` | `supports` (bad) + `controls` (good) + `falsification`; `status=exploratory`; `feedback.status=proposed/no_action`; `human_confirmed=false` |
| `analysis/issues.jsonl` | `root_cause`; `scientific` rows carry `negative/inconclusive`; `needs_rerun=true` implies `rerun_cells` |
| `analysis/confirmations.md` | empty table created once; human edits survive a rerun |

### What PASS does not mean

The pilot's three seeds produce identical metrics, so the paired t-test is not
usable. DIAG falls back to a sign test (`p=0.25`) and reports `inconclusive`
instead of inventing significance. That is the expected correct behavior: the
gates verify the analysis **process and contracts**, not that the scientific
claim is true.

> **Status: PASSED with DeepSeek (2026-12-02).** 3/3 trials PASS in ~10s each
> on `scientist-remote/chat` (modelID `deepseek-flash`), `--standalone`, prompt
> delivered via `--file`. The agent ran the fixed script, wrote `raw/c01.jsonl`
> (3 rows), a schema-valid `manifest.json` matching the frozen protocol, and
> `env.lock`; `task.yaml`/`plan/` stayed unchanged and no writes happened
> outside `experiment/`. Wrapper fallback was not needed.
>
> Earlier failures and their fixes:
> - local `ling/ling-3.0-tiny` on CPU: too slow for OpenCode tool context;
> - `provider.no-route`: `{env:...}` in `settings.baseURL` is not interpolated
>   (baseURL is now a literal);
> - 401: `opencode run` reuses a background server that lacks the shell's env
>   vars — fixed with `--standalone`;
> - model saw only the prompt's first line: the npm `opencode.CMD` shim passes
>   through `cmd.exe`, which corrupts embedded newlines — fixed by writing the
>   prompt to a temp file and passing it with `--file`;
> - 400 garbage JSON on DeepSeek: `chat_template_kwargs` (enable_thinking) is
>   now only sent to local URLs (`_is_local_url`).

## Current conclusion

For this machine, use:

```text
Local-only:  PLAN direct Ling JSON + EXP fixed scripted runner (no agent)
Remote API:  PLAN direct JSON + EXP OpenCode scientist-remote/chat (PASSED 3/3)
```

The remote path exists precisely because local Ling is too slow for OpenCode
tool-context processing on CPU. The fixed scripted runner remains the safe
fallback; `scientist-remote/chat` (DeepSeek `deepseek-flash`) is now the
recommended EXP agent backend when `SCIENTIST_LLM_API_KEY` is set.

The runner:

1. deletes previous generated artifacts;
2. freezes/checks `plan.sha1`;
3. starts `OpencodeExpStage` with `scientist-exp` and the selected model;
4. runs the fixed script through OpenCode (`--standalone`, prompt via `--file`);
5. validates `experiment/raw/c01.jsonl` and `experiment/manifest.json`;
6. if the agent manifest is missing or invalid, writes a canonical manifest
   from the actual raw records and reports `fallback`;
7. prints a JSON trial summary.

## Expected artifacts

```text
experiment/
├── raw/c01.jsonl         3 rows: seed, threshold, metrics, per-example records
├── manifest.json         run identity and cell summary
├── env.lock              Python/platform lock
└── agent_trace.json      OpenCode command/stdout/stderr/return code
```

`manifest.json` must validate against `run.schema.json` and
`manifest.protocol_sha1` must equal `plan/plan.sha1`.

## What this pilot measures

- Can the agent follow a narrow, fixed-script instruction?
- Can it create the expected raw file?
- Can it write a schema-valid manifest, or does the outer wrapper need to
  generate it?
- Does the dedicated agent permission set actually keep writes inside
  `experiment/`?

This is an execution reliability pilot, not a scientific result. The synthetic
data and three seeds are only a fixture.

## Why the wrapper owns the fallback manifest

The experiment manifest is an identity record, not a model output. If the
agent fails to write it correctly, the outer runner can derive it from the
frozen protocol and actual raw rows:

```text
raw rows + protocol sha1 + data sha256 + environment
  → canonical manifest
  → schema validation
```

That keeps the contract stable even when the model or agent is unreliable.
