# Hand-off: run 20261128-230427-2e13

**Outcome:** `error`. Nothing was published.

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (1 test(s) it added), so it is not a safe fallback). Nothing was published.

## What to do next

Check the error below (model provider, git or install). Run the same command again once it is resolved.

## What Guardian measured

- Repository: `/tmp/tmp8g0ld8gs/bug-16`, commit `fba4f3931bb8` on `main`
- Test command: `python -m pytest -q -p no:cacheprovider`
- Test results before any change: 0 passed, 0 failed, 1 errors
- Failing tests:
  - `tests/test_checkout.py`
- Source lines in the tracebacks:
  - `tests/test_checkout.py:3`
  - `shopkit/checkout.py:3`
- Culprit commit (bisect): `fba4f3931bb8` pricing: rename apply_discount to discounted_price and add clamping. the suite passes on its parent 67dc123 and fails from this commit on.

## What was tried

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (1 test(s) it added), so it is not a safe fallback |

## Actions the policy refused

- `tests.lost`: reverting fba4f3931bb8 would delete 1 test(s) it added

## Errors

- LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett
- LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Reproduce

```
guardian show 20261128-230427-2e13          # the full trace
guardian verify-trace 20261128-230427-2e13  # check the trace was not edited
```

Steps 2, tokens 0, cost $0.0000.
