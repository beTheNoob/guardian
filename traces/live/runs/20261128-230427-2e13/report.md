# Guardian report: run 20261128-230427-2e13

**Stopped on an error** (`error`) · fix run · trigger `manual` · /tmp/tmp8g0ld8gs/bug-16

## Result

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (1 test(s) it added), so it is not a safe fallback). Nothing was published.

- Culprit commit (bisect): `fba4f3931bb8`
- Handoff: `handoff.md`
- Next step: Fix the error below and run the same command again.

## Agent team

| Role | Model | Endpoint | Calls | Tokens in | Tokens out | Cost (USD) |
| --- | --- | --- | --- | --- | --- | --- |
| fixer | `openai/gpt-oss-120b` | hosted | 0 | 0 | 0 | 0.0000 |
| fixer (fallback) | `claude-sonnet-5-5` | hosted | 0 | 0 | 0 | 0.0000 |

## Timeline

| Phase | Started | Seconds |
| --- | --- | --- |
| prepare | 23:04:27 | 0.0 |
| reproduce | 23:04:27 | 1.9 |
| diagnose | 23:04:29 | 0.9 |
| map | 23:04:30 | 0.6 |
| fix | 23:04:31 | 240.9 |
| fix | 23:08:32 | 0.3 |

## Diagnosis (measured by Guardian)

Failing tests:
- `tests/test_checkout.py`

Source lines in the tracebacks:
- `tests/test_checkout.py:3`
- `shopkit/checkout.py:3`

Culprit: `fba4f3931bb8` pricing: rename apply_discount to discounted_price and add clamping (the suite passes on its parent 67dc123 and fails from this commit on).

## Code map (Graphify)

Graphify 0.9.122.dist mapped the commit under repair (82 nodes, 126 links) with no model and no repository code run. Graphs built: head (0.3s), before (0.29s).

Broken links found before the fix: 2. Context sent to the fixer: 990 characters.

```text
Failing tests and what they call:
- test_order_total_with_coupon() tests/test_checkout.py:L6 -> order_total() shopkit/checkout.py:L6
- test_order_total_without_coupon() tests/test_checkout.py:L10 -> order_total() shopkit/checkout.py:L6
Code the failure points at:
- order_total() shopkit/checkout.py:L6: called by test_order_total_with_coupon() tests/test_checkout.py:L6, test_order_total_without_coupon() tests/test_checkout.py:L10; calls nothing; 2 test(s) reach it
Symbols the culprit commit removed or added (tests left out):
- removed apply_discount() shopkit/pricing.py:L12
- added discounted_price() shopkit/pricing.py:L12
Links the culprit commit broke (callers that still use a symbol that no longer exists):
- invoice_line() shopkit/invoice.py:L4 still uses apply_discount() shopkit/pricing.py:L12, which no longer exists [calls]; no test reaches this caller
- order_total() shopkit/checkout.py:L6 still uses apply_discount() shopkit/pricing.py:L12, which no longer exists [calls]
```

## Repair ladder

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (1 test(s) it added), so it is not a safe fallback |

## Verification

- Suite `reproduce`: failed (1 errors), 0.9s
- Suite `reproduce_again_1`: failed (1 errors), 1.0s

## Safety

- Actions refused by policy: 1
- Repeated-call loops caught: 0
- Invalid tool calls from models: 0
  - `tests.lost` (fixer): reverting fba4f3931bb8 would delete 1 test(s) it added
- Errors:
  - LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197086, Requested 3295. Please try again in 2m44.592s. Need more tokens? Upgrade to D
  - LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Budget

| | Used | Limit |
| --- | --- | --- |
| Steps | 2 | 25 |
| Tokens | 0 | 400000 |
| Cost (USD) | 0.0000 | 2.0 |
| Time (s) | 244.68 | 900 |

## Trace integrity

Intact: chain intact (29 events). Check it yourself with `guardian verify-trace 20261128-230427-2e13`.
