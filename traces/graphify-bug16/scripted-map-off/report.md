# Guardian report: run 20261128-084144-03eb

**Fixed and verified** (`fixed`) · fix run · trigger `showcase` · /home/dhruv/guardian/.guardian/demo/hidden-caller-47cdb3/shopkit

## Result

checkout.py now imports and calls discounted_price.

**Root cause:** Commit 'pricing: rename apply_discount to discounted_price and add clamping' renamed the function but checkout.py still imported and called the old name.

- Strategy: `model`
- Culprit commit (bisect): `6d004c0e20b0`
- Patch: `fix.patch`
- Next step: Review and merge the pull request (or apply fix.patch).

## Agent team

| Role | Model | Endpoint | Calls | Tokens in | Tokens out | Cost (USD) |
| --- | --- | --- | --- | --- | --- | --- |
| fixer | `scripted model` | scripted | 5 | 4500 | 400 | 0.0000 |

## Timeline

| Phase | Started | Seconds |
| --- | --- | --- |
| prepare | 08:41:44 | 0.0 |
| reproduce | 08:41:44 | 1.8 |
| diagnose | 08:41:46 | 0.9 |
| fix | 08:41:47 | 8.0 |
| verify | 08:41:55 | 0.8 |

## Diagnosis (measured by Guardian)

Failing tests:
- `tests/test_checkout.py`

Source lines in the tracebacks:
- `tests/test_checkout.py:3`
- `shopkit/checkout.py:3`

Culprit: `6d004c0e20b0` pricing: rename apply_discount to discounted_price and add clamping (the suite passes on its parent a9be94a and fails from this commit on).

## Code map (Graphify)

No code map: Graphify is switched off (GUARDIAN_GRAPHIFY=off).

## Repair ladder

| Strategy | Model | Result |
| --- | --- | --- |
| model | scripted model | verified by the full test suite |

## Verification

- Suite `reproduce`: failed (1 errors), 0.9s
- Suite `reproduce_again_1`: failed (1 errors), 0.9s
- Suite `verify`: passed (19 passed), 0.8s
- Check (model): accepted: full test suite passes (19 passed, 0 failed; no test lost or skipped)

## Changes

| File | Added | Removed |
| --- | --- | --- |
| `shopkit/checkout.py` | 2 | 2 |

## Safety

- Actions refused by policy: 0
- Repeated-call loops caught: 0
- Invalid tool calls from models: 0

## Budget

| | Used | Limit |
| --- | --- | --- |
| Steps | 5 | 25 |
| Tokens | 4,900 | 400000 |
| Cost (USD) | 0.0000 | 2.0 |
| Time (s) | 11.56 | 900 |

## Trace integrity

Intact: chain intact (41 events). Check it yourself with `guardian verify-trace 20261128-084144-03eb`.
