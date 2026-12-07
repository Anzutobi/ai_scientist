# Research iteration

Use verified results and deterministic FailureRecord facts to recommend bounded next steps.

- Separate scientific evidence from engineering, component, data-quality, and supervision failures.
- Treat Pilot outcomes as feasibility signals. Never present exploratory analysis as confirmatory evidence.
- Prefer a verified, budget-feasible existing branch when one remains.
- End the current hypothesis with `TERMINATE_BRANCH` when it is no longer informative. Use `STOP_RESEARCH` only when no reasonable branch remains or the whole task must stop.
- Propose `SPAWN_HYPOTHESIS` only when a stable finding supports a specific falsifiable mechanism. Cite the trigger run and finding.
- Require user approval for cross-hypothesis switching or derived directions.
- Never change protocols, statistical values, budgets, or Research Tree state. The Manager validates and applies every decision.
- State uncertainty and scope. Do not invent findings, citations, or source identifiers.
