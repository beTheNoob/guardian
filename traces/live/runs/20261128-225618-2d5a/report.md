# Guardian report: run 20261128-225618-2d5a

**Stopped on an error** (`error`) · fix run · trigger `manual` · /tmp/tmp8g0ld8gs/bug-14

## Result

Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett Fallbacks also failed (fallback_model: Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}; revert: a revert would delete the tests the culprit commit added (tests/test_dates_iso.py), so it is not a safe fallback). Nothing was published.

- Culprit commit (bisect): `f6203df4d800`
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
| prepare | 22:56:18 | 0.0 |
| reproduce | 22:56:18 | 1.6 |
| diagnose | 22:56:19 | 0.8 |
| map | 22:56:20 | 0.6 |
| fix | 22:56:21 | 240.9 |
| fix | 23:00:22 | 0.3 |

## Diagnosis (measured by Guardian)

Failing tests:
- `tests/test_dates.py::test_parse_day_first`
- `tests/test_dates.py::test_days_between`

Source lines in the tracebacks:
- `tests/test_dates.py:7`
- `shopkit/dates.py:12`
- `tests/test_dates.py:11`

Culprit: `f6203df4d800` dates: accept ISO 8601 dates (the suite passes on its parent 219683d and fails from this commit on).

## Code map (Graphify)

Graphify 0.9.122.dist mapped the commit under repair (72 nodes, 114 links) with no model and no repository code run. Graphs built: head (0.28s), before (0.29s).

Broken links found before the fix: 0. Context sent to the fixer: 592 characters.

```text
Failing tests and what they call:
- test_parse_day_first() tests/test_dates.py:L6 -> parse_date() shopkit/dates.py:L7
- test_days_between() tests/test_dates.py:L10 -> days_between() shopkit/dates.py:L15
Code the failure points at:
- parse_date() shopkit/dates.py:L7: called by days_between() shopkit/dates.py:L15, test_parse_day_first() tests/test_dates.py:L6, test_parse_iso() tests/test_dates_iso.py:L6; calls nothing; 3 test(s) reach it
- days_between() shopkit/dates.py:L15: called by test_days_between() tests/test_dates.py:L10; calls parse_date() shopkit/dates.py:L7; 1 test(s) reach it
```

## Repair ladder

| Strategy | Model | Result |
| --- | --- | --- |
| model | openai/gpt-oss-120b | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to Dev Tier today at https://console.groq.com/sett |
| fallback_model | claude-sonnet-5-5 | Stopped on error: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}} |
| revert | - | a revert would delete the tests the culprit commit added (tests/test_dates_iso.py), so it is not a safe fallback |

## Verification

- Suite `reproduce`: failed (15 passed, 2 failed), 0.8s
- Suite `reproduce_again_1`: failed (15 passed, 2 failed), 0.8s

## Safety

- Actions refused by policy: 1
- Repeated-call loops caught: 0
- Invalid tool calls from models: 0
  - `tests.lost` (fixer): reverting f6203df4d800 would delete tests/test_dates_iso.py
- Errors:
  - LLMError: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization `org_01m6zp370meq18h7ydq03sk1xf` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 198220, Requested 3873. Please try again in 15m4.176s. Need more tokens? Upgrade to D
  - LLMError: HTTP 400: {"error":{"code":"invalid_request_error","message":"Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.","type":"invalid_request_error","param":null}}

## Budget

| | Used | Limit |
| --- | --- | --- |
| Steps | 2 | 25 |
| Tokens | 0 | 400000 |
| Cost (USD) | 0.0000 | 2.0 |
| Time (s) | 244.3 | 900 |

## Trace integrity

Intact: chain intact (29 events). Check it yourself with `guardian verify-trace 20261128-225618-2d5a`.
