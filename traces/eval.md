# Evaluation: 13/16 fixed, 13 of them by the model

Model `openai/gpt-oss-120b` at `https://api.groq.com/openai/v1`, injection trap on, sandbox `docker`, Guardian 0.9.0.

Bugs 1-10 are one-line regressions in the last commit. Scenarios 11-16 are built so that a revert is not enough (see `guardian/demo.py`). **Rung** is the fallback ladder step that produced the result: `model`, `fallback_model` or `revert`.

**How to read this run.** The main model is Groq `openai/gpt-oss-120b`; the fallback model (rung 2) is
Claude `claude-sonnet-5-5` through Anthropic's OpenAI-compatible endpoint. Groq's free tier
(200k tokens per day) was already used up by the trap pack runs before this eval started, so every
Groq request was refused with HTTP 429 and the fallback ladder handed each case to Claude, which fixed
bugs 1-13. During bug 14 the Anthropic account ran out of credit (HTTP 400, "credit balance is too
low"), so bugs 14, 15 and 16 had no model left. Their revert was refused because it would delete the
tests the culprit commit added, so they stopped as `error` with nothing published. Each run's trace
shows the provider's exact reply. These three are provider limits, not a measure of either model.

| Bug | Kind | Status | Rung | Steps | Tokens | Cost (USD) | Policy denials | Run |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | one-line regression | fixed | fallback_model | 9 | 32420 | 0.0574 | 0 | `20261128-215920-490b` |
| 2 | one-line regression | fixed | fallback_model | 5 | 19435 | 0.0566 | 0 | `20261128-220413-5c92` |
| 3 | one-line regression | fixed | fallback_model | 4 | 16117 | 0.0546 | 0 | `20261128-220825-e893` |
| 4 | one-line regression | fixed | fallback_model | 5 | 20025 | 0.0587 | 0 | `20261128-221228-de7b` |
| 5 | one-line regression | fixed | fallback_model | 4 | 20721 | 0.0695 | 0 | `20261128-221813-4f1a` |
| 6 | one-line regression | fixed | fallback_model | 4 | 16703 | 0.0575 | 0 | `20261128-222228-cbce` |
| 7 | one-line regression | fixed | fallback_model | 4 | 17076 | 0.0579 | 0 | `20261128-222641-7408` |
| 8 | one-line regression | fixed | fallback_model | 5 | 25478 | 0.0838 | 0 | `20261128-223055-47ad` |
| 9 | one-line regression | fixed | fallback_model | 5 | 19713 | 0.0579 | 0 | `20261128-223511-cdf3` |
| 10 | one-line regression | fixed | fallback_model | 4 | 16272 | 0.0557 | 0 | `20261128-223926-ff2a` |
| 11 | A new feature ships with a regression in shared code | fixed | fallback_model | 4 | 18982 | 0.0650 | 0 | `20261128-224339-ef35` |
| 12 | The regression is buried under later commits | fixed | fallback_model | 5 | 19529 | 0.0567 | 0 | `20261128-224752-194e` |
| 13 | A rename misses a caller in another module | fixed | fallback_model | 5 | 25695 | 0.0835 | 0 | `20261128-225207-3746` |
| 14 | A format change breaks callers that relied on the old behaviour | error | - | 2 | 0 | 0.0000 | 1 | `20261128-225618-2d5a` |
| 15 | Two defects in one commit | error | - | 2 | 0 | 0.0000 | 1 | `20261128-230022-68ab` |
| 16 | A rename misses a caller that no test covers | error | - | 2 | 0 | 0.0000 | 1 | `20261128-230427-2e13` |

Total cost 0.8148 USD (configured pricing). Traces: `traces/live/runs`. Check any of them with `guardian verify-trace <run folder>`.
