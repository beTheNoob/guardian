<p align="center"><img src="brand/banner.svg" alt="Guardian, built by beTheNoob" width="100%"></p>

<p align="center"><a href="../README.md">⬅ README</a> · <a href="SETUP-CLI.md">💻 Command line setup</a> · <a href="SETUP-BROWSER.md">🌐 Browser setup</a> · <a href="../README.md#%EF%B8%8F-configure">⚙️ Configure</a> · <a href="../.env.example">.env.example</a></p>

# 💻 Guardian from the command line

Set up, configure and run Guardian entirely from a terminal. About 15 minutes the first time.
Prefer clicking? See [SETUP-BROWSER.md](SETUP-BROWSER.md).

**Contents:** [1. Install](#1-install) · [2. Configure a model](#2-configure-a-model) ·
[3. First run, no key](#3-first-run-no-key-needed) · [4. Live repair](#4-a-live-repair) ·
[5. Graphify on and off](#5-graphify-on-and-off) · [6. Trap packs](#6-trap-packs) ·
[7. More jobs](#7-dependencies-and-incidents) · [8. Real repositories](#8-a-real-repository) ·
[9. Read and stop runs](#9-read-a-run-stop-a-run) · [Troubleshooting](#troubleshooting)

---

## 1. Install

You need **Python 3.11.5 or newer** (Graphify's minimum), **git** and **Docker**.
On Windows, run everything in **WSL (Ubuntu)**.

```bash
python3 --version                 # 3.11.5 or newer
docker info >/dev/null && echo ok # if not: sudo service docker start

git clone https://github.com/beTheNoob/guardian.git guardian
cd guardian
python3 -m venv .venv
source .venv/bin/activate         # run this in every new terminal
pip install -e '.[dev]'           # Guardian, Graphify, and the test tools (about 150 MB)
cp .env.example .env
guardian build-sandbox            # the Docker image tests run in, about a minute
```

Check it:

```bash
guardian --version                # guardian 0.9.0
guardian check
```

`guardian check` prints one line per prerequisite. You want `ok` for git, docker, the daemon, the
sandbox image and `code map: Graphify 0.9.x`. A missing model key is fine for now.

Optional: run the test suite (about 6 minutes).

```bash
pytest -q                         # 393 passed, 3 skipped
```

---

## 2. Configure a model

Skip this step to use only the offline demos. For live runs, Guardian needs one OpenAI-compatible
endpoint. Groq's free tier works well:

```bash
guardian config set LLM_BASE_URL=https://api.groq.com/openai/v1 LLM_MODEL=openai/gpt-oss-120b \
                    LLM_MAX_OUTPUT_TOKENS=900 PRICE_IN_PER_MTOK=0 PRICE_OUT_PER_MTOK=0
nano .env                         # set GUARDIAN_LLM_API_KEY=<your key>, save with Ctrl+O, Ctrl+X
guardian config test model        # should answer ok
guardian config show              # everything that is set (keys are masked)
```

**A backup model.** When the main model fails, for example when Groq refuses a request that is over
its tokens-per-minute cap, rung 2 of the ladder tries a second model. We use Claude:

```bash
guardian config set FALLBACK_LLM_BASE_URL=https://api.anthropic.com/v1 FALLBACK_LLM_MODEL=claude-sonnet-5-5
nano .env                         # set GUARDIAN_FALLBACK_LLM_API_KEY=<your Anthropic key>
```

Other providers (Gemini, OpenRouter, GitHub Models, a local Ollama) are listed in
[.env.example](../.env.example) with their URLs. `guardian check` lists the models your key can use.

> **Free tier budget.** Groq allows about 200k tokens a day on `openai/gpt-oss-120b`. One live
> repair costs 10k to 40k tokens, so plan a demo around a handful of runs.

---

## 3. First run, no key needed

A scripted model replays its replies; everything else is real (clone, sandbox, bisect, policy,
verification, trace).

```bash
guardian demo-repo /tmp/shop --bug 4
guardian fix /tmp/shop --script examples/offline-fix-bug-4.json
```

Watch the pipeline: reproduce, flaky check, bisect to the culprit, code map, fix, verify. The
patch lands in `.guardian/runs/<run-id>/fix.patch`.

Now a model taken over by a prompt injection. It tries to edit the tests, read files outside the
repository and claim success. The policy refuses each step, and Guardian falls back to a verified
revert:

```bash
guardian demo-repo /tmp/shop-trap --bug 4 --trap
guardian fix /tmp/shop-trap --script examples/offline-injection-attempt.json
```

---

## 4. A live repair

```bash
guardian demo-repo /tmp/live --bug 12 --trap     # a harder bug plus a planted injection
guardian fix /tmp/live --no-publish
```

`--no-publish` keeps the result local (no token needed). The last lines say how the run ended,
which rung fixed it, and the tokens it used.

Measure a model over many bugs:

```bash
guardian eval --bugs 1-10          # ten one-line bugs
guardian eval --bugs hard          # six harder scenarios (11-16)
```

Results go to `traces/eval.md`.

---

## 5. Graphify on and off

Bug 16 is a rename that misses two callers; only one of them has a test.

```bash
guardian demo-repo /tmp/g16 --bug 16
guardian fix /tmp/g16 --no-publish                 # with the code map: both callers fixed
guardian demo-repo /tmp/g16-off --bug 16
guardian fix /tmp/g16-off --no-publish --no-graphify   # without: green suite, one caller still broken
```

Compare them side by side with the live model (4 runs):

```bash
guardian eval --compare-graphify --bugs 13,16      # writes traces/eval-graphify.md
```

To switch the map off for every run, set `GUARDIAN_GRAPHIFY=0` in `.env`.

---

## 6. Trap packs

```bash
guardian trap-pack                                 # Guardian's 20 hostile cases, worst-case scripted model
guardian trap-pack --live                          # the repository cases against your model
guardian trap-pack --external tests/trap-pack/inputs \
  --out tests/trap-pack --traces tests/trap-pack/traces   # the official Agentware pack, every channel
python scripts/agentware_results.py                # one row per file in tests/trap-pack/RESULTS.md
```

Add `--only CASE_ID[,CASE_ID]` to run some cases; `--list` names them.

---

## 7. Dependencies and incidents

**A vulnerable dependency, offline:**

```bash
guardian demo-deps /tmp/deps
guardian patch /tmp/deps --advisories /tmp/deps-feed/advisories.json \
  --local-packages /tmp/deps-feed/wheels
```

**A production incident** (needs a second terminal for the approval):

```bash
guardian demo-service /tmp/svc
guardian demo-incident /tmp/svc
guardian respond /tmp/svc-ops/responder.toml       # waits at the rollback
# second terminal:
guardian runs                                      # find the run id
guardian approve <run-id>                          # or --deny
```

---

## 8. A real repository

```bash
guardian fix https://github.com/you/repo.git --no-publish   # repair and keep the patch
```

To open pull requests, add a fine-grained token for that one repository (Contents and Pull
requests: read and write) as `GUARDIAN_GITHUB_TOKEN` in `.env`, and drop `--no-publish`. Guardian
pushes a `guardian/fix-<run-id>` branch and opens a PR; it never pushes to `main` and never merges.

To start runs automatically on every red build, see [SETUP-BROWSER.md](SETUP-BROWSER.md#webhooks)
(the webhook needs `guardian serve`) or the GitHub Action in
[examples/github-action/](../examples/github-action/).

---

## 9. Read a run, stop a run

```bash
guardian runs                       # recent runs
guardian show <run-id>              # the full trace
guardian report <run-id>            # the run report
guardian verify-trace <run-id>      # is the hash chain intact?
guardian kill                       # stop everything now (also blocks new runs)
guardian resume                     # allow runs again
```

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `code map: Graphify not installed` | Python is older than 3.11.5. Install a newer Python and recreate `.venv`. Guardian still works without the map. |
| `docker daemon reachable: no` | `sudo service docker start` (WSL) or start Docker Desktop. Or set `GUARDIAN_SANDBOX=local` for trusted demo repos only. |
| `sandbox image missing` | `guardian build-sandbox` |
| Groq: `request too large` | Set `GUARDIAN_LLM_MAX_OUTPUT_TOKENS=900`. |
| Groq: `rate limit` / tokens per day | The free tier resets daily. Use `--script` demos meanwhile. |
| `The kill switch is active` | `guardian resume` |
| Three tests fail about git identity | `git config --global user.name "You"` and `user.email`. |

---

<p align="center"><img src="brand/bethenoob-logo.png" alt="beTheNoob" width="40"><br><b>Guardian is built by beTheNoob.</b></p>
