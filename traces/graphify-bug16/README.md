# Graphify on and off: bug 16

Bug 16 (`guardian demo-repo DIR --bug 16`): a commit renames `apply_discount` to `discounted_price` and misses two
callers. `checkout.py` has a test; `invoice.py` has none. The three runs below are the real traces, copied from the
run folders; check any of them with `guardian verify-trace traces/graphify-bug16/<folder>`.

| Run | Model | Code map | Result | Files fixed | Model steps | Tokens (in + out) | Wall clock |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [scripted-map-on](scripted-map-on/) | scripted | on | fixed, impact check refused the first half fix | `checkout.py`, `invoice.py` | 9 | 8,820 | 20.4 s |
| [scripted-map-off](scripted-map-off/) | scripted | off | "fixed": suite green, `invoice.py` still broken | `checkout.py` | 5 | 4,900 | 11.6 s |
| [live-map-on](live-map-on/) | Groq `openai/gpt-oss-120b` | on | fixed, impact check passed first time | `checkout.py`, `invoice.py` | 10 | 38,200 | 132.1 s |

**In one line: with Graphify, Guardian fixed the whole bug (both broken callers); without it, it shipped a
small fix that turned the tests green and left the untested caller broken.**

## What this shows

- **Correctness, measured.** Without the map the run ends "fixed" with a green suite and ships a module that fails
  the first time `invoice_line()` is called. With the map, Guardian found both broken links before the fix (the
  code map handed to the model was 986 characters, about 250 tokens), refused the half fix in the scripted run,
  and the live model fixed both callers on its first attempt.
- **Cost of the map.** Each Graphify graph took 0.34 to 0.72 s (80 nodes, about 125 links), three or four graphs
  per run, with no model and no repository code run.
- **Tokens and time.** In the scripted pair the map run used 4 more steps, 3,920 more tokens and 8.8 s more,
  because doing the job completely takes more work than shipping half of it. The scripted model's token counts
  are fixed per step, so they show the extra steps, not what a real model would spend.

## What this does not show

There is no live run with the map off, so this repository makes **no claim that Graphify saves tokens or time**
with a real model. `guardian eval --compare-graphify --bugs 13,16` measures that (each case with and without the
map, same model) and writes `traces/eval-graphify.md`.
