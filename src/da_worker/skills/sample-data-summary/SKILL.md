---
name: sample-data-summary
description: Summarize a CSV dataset with a small preview.
tools:
  - name: summarize_csv
    description: Return CSV row count, columns, and a bounded preview.
    script: scripts/summarize_csv.py
---
# Sample Data Summary

Use `summarize_csv` to inspect a CSV before choosing more specific analysis
steps. This skill is also the template for adding new skill packages.

## Tool arguments

Pass a JSON object on stdin:

```json
{
  "arguments": {
    "path": "data/example.csv",
    "preview_rows": 3
  }
}
```

- `path` is required and must be relative to the workspace.
- `preview_rows` is optional and defaults to `5`; its maximum is `20`.

The script runs with the workspace as its current directory. It returns JSON
with `row_count`, `columns`, and `preview`. On failure it returns
`{"ok": false, "error": "..."}` and exits nonzero.

## Creating another skill

Copy this directory, then:

1. Rename the directory and update the frontmatter `name` to the same
   lowercase kebab-case value.
2. Update the description and instructions for the new analytical method.
3. Declare each callable `.py` script with a unique tool name.
4. Keep script paths relative and inside the skill directory.
5. Read one JSON object from stdin and emit JSON or text through stdout.
6. Add tests using a temporary workspace and representative input data.
