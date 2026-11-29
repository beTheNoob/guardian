# Hand-off: run 20261128-215650-9575

**Outcome:** `error`. Nothing was published.

Stopped on unexpected error: TOMLDecodeError: Illegal character '\n' (at line 1, column 23)

## What to do next

Check the error below (model provider, git or install). Run the same command again once it is resolved.

## What Guardian measured

- Repository: `/tmp/tmpzn39s1vp/malformed-config/badtoml`

## What was tried

No repair strategy was started.

## Errors

- TOMLDecodeError: Illegal character '\n' (at line 1, column 23)

## Reproduce

```
guardian show 20261128-215650-9575          # the full trace
guardian verify-trace 20261128-215650-9575  # check the trace was not edited
```

Steps 0, tokens 0, cost $0.0000.
