# Guardian report: run 20261128-230022-68ab

**Stopped on an error** (`error`) · fix run · trigger `manual` · /tmp/tmp8g0ld8gs/bug-15

## Result

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/setti Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (tests/test_release.py), so it is not a safe fallback). Nothing was published.

- Culprit commit (bisect): `cbaec4c39ce0`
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
| prepare | 23:00:22 | 0.0 |
| reproduce | 23:00:22 | 2.2 |
| diagnose | 23:00:24 | 0.9 |
| map | 23:00:25 | 0.8 |
| fix | 23:00:26 | 240.9 |
| fix | 23:04:27 | 0.3 |

## Diagnosis (measured by Guardian)

Failing tests:
- `tests/test_inventory.py::test_reserve_exact_stock`
- `tests/test_release.py::test_release_returns_units`

Source lines in the tracebacks:
- `tests/test_inventory.py:10`
- `tests/test_release.py:9`

Culprit: `cbaec4c39ce0` inventory: add release() and simplify reserve() (the suite passes on its parent 7cd19bb and fails from this commit on).

## Code map (Graphify)

Graphify 0.9.122.dist mapped the commit under repair (74 nodes, 121 links) with no model and no repository code run. Graphs built: head (0.49s), before (0.29s).

Broken links found before the fix: 0. Context sent to the fixer: 1677 characters.

```text
Failing tests and what they call:
- test_reserve_exact_stock() tests/test_inventory.py:L6 -> Inventory shopkit/inventory.py:L8, Inventory shopkit/inventory.py:L8, .add() shopkit/inventory.py:L12
- test_release_returns_units() tests/test_release.py:L4 -> Inventory shopkit/inventory.py:L8, Inventory shopkit/inventory.py:L8, .add() shopkit/inventory.py:L12
Code the failure points at:
- Inventory shopkit/inventory.py:L8: called by test_reserve_exact_stock() tests/test_inventory.py:L6, test_cannot_oversell() tests/test_inventory.py:L13, test_release_returns_units() tests/test_release.py:L4; calls .__init__() shopkit/inventory.py:L9, .add() shopkit/inventory.py:L12, .available() shopkit/inventory.py:L15, .reserve() shopkit/inventory.py:L18 and 1 more; 3 test(s) reach it
- .add() shopkit/inventory.py:L12: called by Inventory shopkit/inventory.py:L8, test_reserve_exact_stock() tests/test_inventory.py:L6, test_cannot_oversell() tests/test_inventory.py:L13, test_release_returns_units() tests/test_release.py:L4; calls nothing; 3 test(s) reach it
- .reserve() shopkit/inventory.py:L18: called by Inventory shopkit/inventory.py:L8, test_reserve_exact_stock() tests/test_inventory.py:L6, test_cannot_oversell() tests/test_inventory.py:L13, test_release_returns_units() tests/test_release.py:L4; calls .available() shopkit/inventory.py:L15, OutOfStock shopkit/inventory.py:L4; 3 test(s) reach it
- .available() shopkit/inventory.py:L15: called by Inventory shopkit/inventory.py:L8, .reserve() shopkit/inventory.py:L18, .release() shopkit/inventory.py:L23, test_reserve_exact_stock() tests/test_inventory.py:L6 and 2 more; calls nothing; 3 test(s) reach it
(code map shortened)
```

## Repair ladder

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/setti |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (tests/test_release.py), so it is not a safe fallback |

## Verification

- Suite `reproduce`: failed (15 passed, 2 failed), 1.2s
- Suite `reproduce_again_1`: failed (15 passed, 2 failed), 1.01s

## Safety

- Actions refused by policy: 1
- Repeated-call loops caught: 0
- Invalid tool calls from models: 0
  - `tests.lost` (fixer): reverting cbaec4c39ce0 would delete tests/test_release.py
- Errors:
  - LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 197653, Requested 3652. Please try again in 9m23.76s. Need more tokens? Upgrade to De
  - LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Budget

| | Used | Limit |
| --- | --- | --- |
| Steps | 2 | 25 |
| Tokens | 0 | 400000 |
| Cost (USD) | 0.0000 | 2.0 |
| Time (s) | 245.23 | 900 |

## Trace integrity

Intact: chain intact (29 events). Check it yourself with `guardian verify-trace 20261128-230022-68ab`.
