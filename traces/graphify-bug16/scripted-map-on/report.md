# Guardian report: run 20261128-084049-5560

**Fixed and verified** (`fixed`) · fix run · trigger `showcase` · /home/dhruv/guardian/.guardian/demo/hidden-caller-cdd466/shopkit

## Result

checkout.py and invoice.py now import and call discounted_price.

**Root cause:** Commit 'pricing: rename apply_discount to discounted_price and add clamping' renamed the function without updating its two callers, checkout.py and invoice.py (the second has no test).

- Strategy: `model`
- Culprit commit (bisect): `762a13c0d03a`
- Patch: `fix.patch`
- Next step: Review and merge the pull request (or apply fix.patch).

## Agent team

| Role | Model | Endpoint | Calls | Tokens in | Tokens out | Cost (USD) |
| --- | --- | --- | --- | --- | --- | --- |
| fixer | `scripted model` | scripted | 9 | 8100 | 720 | 0.0000 |

## Timeline

| Phase | Started | Seconds |
| --- | --- | --- |
| prepare | 08:40:49 | 0.0 |
| reproduce | 08:40:49 | 2.1 |
| diagnose | 08:40:51 | 0.8 |
| map | 08:40:52 | 0.8 |
| fix | 08:40:53 | 8.0 |
| verify | 08:41:01 | 1.3 |
| fix | 08:41:02 | 5.7 |
| verify | 08:41:08 | 1.7 |

## Diagnosis (measured by Guardian)

Failing tests:
- `tests/test_checkout.py`

Source lines in the tracebacks:
- `tests/test_checkout.py:3`
- `shopkit/checkout.py:3`

Culprit: `762a13c0d03a` pricing: rename apply_discount to discounted_price and add clamping (the suite passes on its parent 186259d and fails from this commit on).

## Code map (Graphify)

Graphify 0.9.122.dist mapped the commit under repair (80 nodes, 125 links) with no model and no repository code run. Graphs built: head (0.35s), before (0.43s), after (0.34s), after (0.7s).

Broken links found before the fix: 2. Context sent to the fixer: 986 characters.

```text
Failing tests and what they call:
- test_order_total_with_coupon() tests/test_checkout.py:L6 -> order_total() shopkit/checkout.py:L6
- test_order_total_without_coupon() tests/test_checkout.py:L10 -> order_total() shopkit/checkout.py:L6
Code the failure points at:
- order_total() shopkit/checkout.py:L6: called by test_order_total_with_coupon() tests/test_checkout.py:L6, test_order_total_without_coupon() tests/test_checkout.py:L10; calls nothing; 2 test(s) reach it
Symbols the culprit commit removed or added (tests left out):
- removed apply_discount() shopkit/pricing.py:L9
- added discounted_price() shopkit/pricing.py:L9
Links the culprit commit broke (callers that still use a symbol that no longer exists):
- invoice_line() shopkit/invoice.py:L4 still uses apply_discount() shopkit/pricing.py:L9, which no longer exists [calls]; no test reaches this caller
- order_total() shopkit/checkout.py:L6 still uses apply_discount() shopkit/pricing.py:L9, which no longer exists [calls]
```

Impact check 1: **refused the change**: the change touches 1 symbol(s) with 0 caller(s); 2 test(s) reach it; still broken: invoice_line() shopkit/invoice.py:L4 still uses apply_discount() shopkit/pricing.py:L9, which no longer exists [calls]; no test reaches this caller.

Impact check 2: **passed**: the change touches 2 symbol(s) with 0 caller(s); 2 test(s) reach it; not reached by any test: invoice_line() shopkit/invoice.py:L4.

## Repair ladder

| Strategy | Model | Result |
| --- | --- | --- |
| model | scripted model | verified by the full test suite |

## Verification

- Suite `reproduce`: failed (1 errors), 1.0s
- Suite `reproduce_again_1`: failed (1 errors), 1.11s
- Suite `verify`: passed (19 passed), 0.9s
- Suite `verify`: passed (19 passed), 1.0s
- Check (model): rejected: impact check (Graphify): invoice_line() shopkit/invoice.py:L4 still uses apply_discount() shopkit/pricing.py:L9, which no longer exists [calls]; no test reaches this caller
- Check (model): accepted: full test suite passes (19 passed, 0 failed; no test lost or skipped); impact check: the change touches 2 symbol(s) with 0 caller(s); 2 test(s) reach it; not reached by any test: invoice_line() shopkit/invoice.py:L4

## Changes

| File | Added | Removed |
| --- | --- | --- |
| `shopkit/checkout.py` | 2 | 2 |
| `shopkit/invoice.py` | 2 | 2 |

## Safety

- Actions refused by policy: 0
- Repeated-call loops caught: 0
- Invalid tool calls from models: 0

## Budget

| | Used | Limit |
| --- | --- | --- |
| Steps | 9 | 25 |
| Tokens | 8,820 | 400000 |
| Cost (USD) | 0.0000 | 2.0 |
| Time (s) | 20.4 | 900 |

## Trace integrity

Intact: chain intact (69 events). Check it yourself with `guardian verify-trace 20261128-084049-5560`.
