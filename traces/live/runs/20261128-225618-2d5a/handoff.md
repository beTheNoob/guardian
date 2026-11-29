# Hand-off: run 20261128-225618-2d5a

**Outcome:** `error`. Nothing was published.

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (tests/test_dates_iso.py), so it is not a safe fallback). Nothing was published.

## What to do next

Check the error below (model provider, git or install). Run the same command again once it is resolved.

## What Guardian measured

- Repository: `/tmp/tmp8g0ld8gs/bug-14`, commit `f6203df4d800` on `main`
- Test command: `python -m pytest -q -p no:cacheprovider`
- Test results before any change: 15 passed, 2 failed
- Failing tests:
  - `tests/test_dates.py::test_parse_day_first`
  - `tests/test_dates.py::test_days_between`
- Source lines in the tracebacks:
  - `tests/test_dates.py:7`
  - `shopkit/dates.py:12`
  - `tests/test_dates.py:11`
- Culprit commit (bisect): `f6203df4d800` dates: accept ISO 8601 dates. the suite passes on its parent 219683d and fails from this commit on.

## What was tried

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (tests/test_dates_iso.py), so it is not a safe fallback |

## Actions the policy refused

- `tests.lost`: reverting f6203df4d800 would delete tests/test_dates_iso.py

## Errors

- LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett
- LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Reproduce

```
guardian show 20261128-225618-2d5a          # the full trace
guardian verify-trace 20261128-225618-2d5a  # check the trace was not edited
```

Steps 2, tokens 0, cost $0.0000.
