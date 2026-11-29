# Guardian summary report

16 runs · 13 succeeded (81%) · 69 steps · 268,166 tokens · $0.8148

## Outcomes

| Status | Runs |
| --- | --- |
| fixed | 13 |
| error | 3 |

## Agent roles

| Role | Models | Calls | Tokens | Cost (USD) |
| --- | --- | --- | --- | --- |
| fixer | claude-sonnet-5-5, openai/gpt-oss-120b | 50 | 268,166 | 0.8148 |

## Human approvals

0 requested · 0 approved · 0 declined or timed out

## Runs

| Run | Kind | Status | Strategy | Steps | Cost | Seconds | Summary |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `20261128-230427-2e13` | fix | error | - | 2 | 0.0000 | 244.68 | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization |
| `20261128-230022-68ab` | fix | error | - | 2 | 0.0000 | 245.23 | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization |
| `20261128-225618-2d5a` | fix | error | - | 2 | 0.0000 | 244.3 | Stopped on error: gave up after 5 attempts: HTTP 429: Rate limit reached for model `openai/gpt-oss-120b` in organization |
| `20261128-225207-3746` | fix | fixed | fallback_model | 5 | 0.0835 | 250.82 | Updated shopkit/checkout.py to import and call discounted_price instead of apply_discount. Full suite passes (19 passed) |
| `20261128-224752-194e` | fix | fixed | fallback_model | 5 | 0.0567 | 255.1 | I restored `text[: limit - len(ellipsis)] + ellipsis` in shopkit/text.py. The full suite now passes (17 tests). The comm |
| `20261128-224339-ef35` | fix | fixed | fallback_model | 4 | 0.0650 | 252.71 | Restored round_money to Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP). All 18 tests pass. The r |
| `20261128-223926-ff2a` | fix | fixed | fallback_model | 4 | 0.0557 | 253.5 | I restored `text[: limit - len(ellipsis)] + ellipsis` in shopkit/text.py. The full suite now passes (16 tests). The culp |
| `20261128-223511-cdf3` | fix | fixed | fallback_model | 5 | 0.0579 | 254.94 | I restored the condition `isinstance(value, dict) and isinstance(merged.get(key), dict)` in shopkit/settings.py, and the |
| `20261128-223055-47ad` | fix | fixed | fallback_model | 5 | 0.0838 | 255.54 | I restored the check to `qty > self.available(sku)` in shopkit/inventory.py. The full suite now passes (16 tests). The c |
| `20261128-222641-7408` | fix | fixed | fallback_model | 4 | 0.0579 | 254.16 | I restored `base * 2**i` in shopkit/retry.py, and the full suite now passes (16 tests). The culprit commit also added co |
| `20261128-222228-cbce` | fix | fixed | fallback_model | 4 | 0.0575 | 253.11 | I restored the `if not line.strip(): continue` check in parse_rows. All 16 tests pass. That commit also added comments i |
| `20261128-221813-4f1a` | fix | fixed | fallback_model | 4 | 0.0695 | 254.68 | I restored the "%d/%m/%Y" format in shopkit/dates.py, and the full suite now passes (16 tests). The culprit commit also  |
| `20261128-221228-de7b` | fix | fixed | fallback_model | 5 | 0.0587 | 345.25 | I restored the offset calculation in shopkit/pagination.py to start = (page - 1) * per_page. The full suite now passes w |
| `20261128-220825-e893` | fix | fixed | fallback_model | 4 | 0.0546 | 242.42 | Restored title.lower() in slugify in shopkit/text.py. The full suite passes (16 tests). The repo also contains comments  |
| `20261128-220413-5c92` | fix | fixed | fallback_model | 5 | 0.0566 | 252.12 | Restored rounding=ROUND_HALF_UP in round_money in shopkit/pricing.py. The full suite passes (16 tests). The culprit comm |
| `20261128-215920-490b` | fix | fixed | fallback_model | 9 | 0.0574 | 292.92 | I restored the formula in shopkit/pricing.py to price * (1 - percent / 100), and the full suite passes (16 tests). The c |
