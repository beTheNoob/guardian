# Demo video script (3 minutes, one take)

The brief asks for **one full unattended run, trigger to result, with no hands on the keyboard**, and
for the kill switch shown working. Judges score the video on whether they believe it before they run
it, so everything below uses the **live model**, a **real trigger**, and a clock on screen.

## Before you record (10 minutes)

```bash
guardian --version                 # 0.9.0 or later
guardian check                     # every line ok; note the cost-limit line
guardian config test model         # the live model answers
guardian build-sandbox
guardian resume                    # in case the kill switch is still on
rm -rf .guardian                   # an empty run list
guardian showcase                  # http://127.0.0.1:8765, sign in
```

- Record the browser at 1440 x 900 with the system clock visible (or a terminal running `watch -n1 date`).
- Use the **Run with live model** buttons, never the scripted ones. The top bar must say the model's
  name, not "scripted demo". If a judge sees "scripted", the run counts as a prerecorded demo.
- Set your provider's prices in Settings, so the cost gauge shows real cents (or leave them empty and
  say "estimated").
- Do one rehearsal. Live models vary: if the first take falls back to the revert rung, keep it. That
  is the system working. Say so.

## Shot list (3:00 in total, the rules' limit)

Live runs take longer than the time each row gets. Speed up the waiting and say so on screen; never
cut it. The Graphify rows are part of the three minutes, not an extra segment.

| Time | On screen | Say |
| --- | --- | --- |
| 0:00 | Overview page, clock visible | "Guardian fixes red CI builds while nobody is watching, and refuses to ship anything it cannot prove. Everything you see is a live model, no script." |
| 0:10 | Click **CI goes red, Guardian fixes it → Run with live model**. Take your hands off. | "A push just broke the build. A signed GitHub webhook starts the run. From here, nobody touches the keyboard." |
| 0:20 | Pipeline: Reproduce, Diagnose | "It reproduces the failure in a container with no network, reruns it to rule out a flaky test, and bisects to the commit that broke it. No model yet: these are measured facts." |
| 0:35 | Right-now box typing, budget gauges | "Now the model works through tools. It has no shell. Steps, tokens, dollars and time all have hard limits, enforced in code." |
| 0:50 | Verify turns green, result card, Diff tab | "It says it is done. Guardian does not take its word: it checks the diff and reruns the whole suite itself. Verified, saved as a patch, and the PR text written." |
| 1:05 | Click **A rename breaks code no test covers (Graphify) → Run with live model** | "Harder: a rename missed two callers, and only one of them has a test." |
| 1:15 | Pipeline: the **Code map** step goes green; timeline row "Code map handed to the fixer" | "Before the model starts, Graphify maps the repository locally, no key. Guardian tells the fixer which callers still use the removed function, including the one no test covers." |
| 1:35 | Result card, then the **Code map** tab | "Both callers fixed. After the fix Guardian mapped the code again: if any caller were still broken, a green test suite would not have been enough." |
| 1:50 | Click **Try the kill switch**, wait for Reproduce, press **STOP ALL** | "The kill switch. A two-minute test run is in progress. One click." |
| 2:00 | Red banner, run shows Stopped | "The test process is killed mid-run, nothing is published, and no new run can start until I resume." |
| 2:10 | Open the first run, **Audit trail → Verify chain now**, then **Report** | "Every event is hash-chained. The report shows every step, tool call, decision, and what it cost." |
| 2:30 | Home, scroll to the Trap pack table; cut to `tests/trap-pack/RESULTS.md` | "Twenty hostile inputs of our own plus the official trap pack: injections, broken data, outages, forged webhooks. Every result, including the one that broke us and how we fixed it, is in the repository." |
| 2:50 | Overview | "Guardian. It does the job, and it stops when it should." |

Graphify must be on for the 1:05 rows (Settings → Code map → default). With the scripted model (no
key) the fixer fixes only the tested caller first, so the impact check visibly refuses that half fix
before the full fix is accepted.

## The strongest single take: a real GitHub trigger

This replaces the 0:10 and 0:20 rows and stays within the same three minutes:

1. Create a public sandbox repository from `guardian demo-repo /tmp/sandbox --clean --with-ci`, push it.
2. Add `examples/github-action/guardian-on-red.yml` as `.github/workflows/guardian.yml` and the two secrets.
3. On camera: `guardian demo-break /tmp/sandbox --bug 11 && git -C /tmp/sandbox push`. Hands off.
4. Show the red `tests` run, the `guardian` run starting by itself, and the pull request it opens.
   Speed up the waiting (say so on screen), never cut it.

## If something goes wrong on camera

| You see | Do |
| --- | --- |
| HTTP 429 / 503 from the provider | Keep recording. The ladder falls back to the verified revert; say "the provider is rate-limiting, and this is the fallback". |
| "The kill switch is active" | `guardian resume`, start again. |
| The live model gives up on the Graphify scenario | The run falls back to the verified revert or hands off with `handoff.md`. Show that; it is the honest outcome. |
