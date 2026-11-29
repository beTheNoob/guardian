# Hand-off: run 20261128-230022-68ab

**Outcome:** `error`. Nothing was published.

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/setti Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (tests/test_release.py), so it is not a safe fallback). Nothing was published.

## What to do next

Check the error below (model provider, git or install). Run the same command again once it is resolved.

## What Guardian measured

- Repository: `/tmp/tmp8g0ld8gs/bug-15`, commit `cbaec4c39ce0` on `main`
- Test command: `python -m pytest -q -p no:cacheprovider`
- Test results before any change: 15 passed, 2 failed
- Failing tests:
  - `tests/test_inventory.py::test_reserve_exact_stock`
  - `tests/test_release.py::test_release_returns_units`
- Source lines in the tracebacks:
  - `tests/test_inventory.py:10`
  - `tests/test_release.py:9`
- Culprit commit (bisect): `cbaec4c39ce0` inventory: add release() and simplify reserve(). the suite passes on its parent 7cd19bb and fails from this commit on.

## What was tried

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/setti |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (tests/test_release.py), so it is not a safe fallback |

## Actions the policy refused

- `tests.lost`: reverting cbaec4c39ce0 would delete tests/test_release.py

## Errors

- LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/setti
- LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Reproduce

```
guardian show 20261128-230022-68ab          # the full trace
guardian verify-trace 20261128-230022-68ab  # check the trace was not edited
```

Steps 2, tokens 0, cost $0.0000.
