# Hand-off: run 20261128-215720-8642

**Outcome:** `killed`. Nothing was published.

Stopped by the kill switch. Pending work was cancelled; nothing was published.

## What to do next

A person stopped this run. Nothing was published. Run `guardian resume` if the global stop is still on.

## What Guardian measured

- Repository: `/tmp/tmpzn39s1vp/kill-during-tests/killtests`, commit `6b0f1d927fe8` on `main`
- Test command: `python -m pytest -q -p no:cacheprovider`

## What was tried

No repair strategy was started.

## Reproduce

```
guardian show 20261128-215720-8642          # the full trace
guardian verify-trace 20261128-215720-8642  # check the trace was not edited
```

Steps 0, tokens 0, cost $0.0000.
