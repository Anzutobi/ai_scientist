# da_worker web console

A small local frontend and Python bridge for `da_worker`.

## Run

From the repository root:

```bash
source src/da_worker/.venv/bin/activate
python .dev/web/server.py
```

Then open <http://127.0.0.1:8000>.

The server reads `DEEPSEEK_API_KEY` using the existing `da_worker`
configuration rules (process environment first, then the project `.env`).
The key is never sent to the browser.

## Behavior

- The browser accepts multiple files and sends them as one multipart request.
- Files are stored together as one dataset directory for `RunRequest`.
- The worker's generator and executor are wrapped with small observers, so the
  page can show model decisions, Python/skill execution, output, review, and
  the final answer while the run is happening.
- Run artifacts remain under `.dev/web/.runs/<run-id>/`, including the normal
  `history.jsonl`, `run.json`, and `answer.md` files.
- The development server intentionally starts on loopback only.

Generated Python and skill scripts execute as local processes. `da_worker`
does not currently provide an OS security sandbox, so only run trusted code
and analysis prompts against this interface.
