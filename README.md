<div align="center">

<img src="docs/brand/banner.svg" alt="Guardian, built by beTheNoob" width="100%">

<br>

**Guardian repairs failing builds without a human, then proves the fix before it ships anything.**

<br>

<a href="docs/SETUP-CLI.md"><img src="https://img.shields.io/badge/💻_Setup-Command_line-0B1220?style=for-the-badge" alt="Command line setup"></a>
<a href="docs/SETUP-BROWSER.md"><img src="https://img.shields.io/badge/🌐_Setup-Browser_dashboard-0B1220?style=for-the-badge" alt="Browser setup"></a>
<a href="#%EF%B8%8F-configure"><img src="https://img.shields.io/badge/⚙️_Configure-.env_and_Settings-FF3200?style=for-the-badge" alt="Configure"></a>

![version](https://img.shields.io/badge/version-0.9.0-2563eb) ![python](https://img.shields.io/badge/python-3.11.5%2B-3776ab) ![tests](https://img.shields.io/badge/tests-393%20passing-16a34a) ![trap pack](https://img.shields.io/badge/official%20trap%20pack-20%20files-FF3200) ![sandbox](https://img.shields.io/badge/sandbox-Docker%2C%20no%20network-0ea5e9) ![code map](https://img.shields.io/badge/code%20map-Graphify-7c3aed) ![models](https://img.shields.io/badge/models-Groq%20%2B%20Claude-f59e0b) ![licence](https://img.shields.io/badge/licence-Apache--2.0-64748b)

**Track:** Developer Workflow &nbsp;·&nbsp; **Built by** <img src="docs/brand/bethenoob-logo.png" alt="" height="16"> **beTheNoob**

</div>

## 🧭 Start here

| I want to… | Go to |
| --- | --- |
| Install and run it from the terminal, step by step | **[docs/SETUP-CLI.md](docs/SETUP-CLI.md)** |
| Install once, then run and configure everything from the browser | **[docs/SETUP-BROWSER.md](docs/SETUP-BROWSER.md)** |
| Set the model, keys, budgets and extras | **[Configure](#%EF%B8%8F-configure)** · [.env.example](.env.example) (every setting, commented) |
| Try it in two minutes with no API key | **[Quick start](#-quick-start)** |
| See how a repair works | [How it works](#-how-it-works) · [AGENT.md](AGENT.md) |
| Check the safety rules and the evidence | [Safety](#%EF%B8%8F-safety-enforced-in-code) · [SAFETY.md](SAFETY.md) (includes known gaps) · [Evidence](#-evidence) |
| The long guide with every test project | [docs/SETUP.md](docs/SETUP.md) |

<p align="center">
  <img src="docs/dashboard.png" alt="The Guardian dashboard during a run" width="100%"><br>
  <img src="docs/code-map.png" alt="The Code map tab" width="100%">
</p>

---

## ✨ What it does

| | Job | What Guardian does |
| --- | --- | --- |
| 🔧 | **Red build** | Reproduces the failure in a locked-down container, bisects to the culprit commit, lets a model repair the source, then reruns the **full** suite itself before it opens a PR. |
| 📦 | **Vulnerable dependency** | Upgrades pins with a published advisory (PyPI and npm). If the upgrade breaks the build, the same repair loop adapts the code. |
| 🚨 | **Production incident** | Answers the alert, reads logs, metrics and deploy history, runs safe runbook steps, **asks a human** before a rollback, checks recovery itself, and writes the postmortem. |
| 🕸️ | **Code map (Graphify)** | Maps the repository before the fix (what the failing tests call, who calls that, which links the culprit broke) and **refuses a fix that leaves any caller broken**, even with every test green. |

Guardian's own code enforces the rules, not the prompt: the model gets no shell, cannot edit tests,
cannot push to `main`, and nothing is published until Guardian's own test run says so.

---

## 🏆 Advantages

<img src="docs/brand/advantages.svg" alt="Why Guardian: proven fixes, safe by construction, whole-bug fixes with Graphify, hard budgets, a fallback ladder, a full audit trail" width="100%">

| | Advantage | Why it matters |
| :---: | --- | --- |
| ✅ | **Proven, not promised** | Guardian reruns the full suite itself; the model's "done" is never enough. |
| 🔒 | **Safe by construction** | The model has no shell and cannot edit tests or push to `main`. |
| 🕸️ | **Fixes the whole bug** | The Graphify impact check refuses a fix that leaves any caller broken. |
| 💸 | **Hard budgets** | Steps, tokens, dollars and wall clock are capped in code. |
| 🪜 | **Never stuck** | Model → backup model → verified revert → hand-off for a human. |
| 🔗 | **Fully auditable** | Hash-chained traces, live view, and a kill switch that stops it mid-run. |

---

## 🌍 Real use cases

<img src="docs/brand/usecases.svg" alt="Use cases: red CI, security advisories, production incidents, risky renames, flaky tests, untrusted contributions" width="100%">

| | Use case | What Guardian does | Try it |
| :---: | --- | --- | --- |
| 🔴 | **Red CI on main** | Reproduces, bisects, repairs, verifies, opens a PR | `guardian fix REPO` |
| 📦 | **Security advisories** | Upgrades the vulnerable pin and adapts the code | `guardian patch REPO` |
| 🚨 | **Production incidents** | Probes, reads logs, safe steps, asks before rollback, postmortem | `guardian respond CONFIG` |
| ✏️ | **Risky renames and refactors** | Catches callers a rename missed, even untested ones | `guardian demo-repo /tmp/r --bug 16` |
| 🧪 | **Flaky test triage** | Reruns first, so a flaky test is reported, not "fixed" | dashboard → *A flaky test, not a broken build* |
| 🛡️ | **Untrusted contributions** | Refuses instructions planted in code, commits, test output or logs | `guardian trap-pack` |

---

## 🚀 Quick start

> You need **Python 3.11.5+**, **git** and **Docker**. On Windows, use **WSL (Ubuntu)**.
> No API key is needed to try it.

```bash
git clone https://github.com/beTheNoob/guardian.git guardian && cd guardian
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'          # Guardian + Graphify and its tree-sitter grammars
cp .env.example .env
guardian build-sandbox           # the Docker image tests run in (about a minute)
guardian check                   # everything should say "ok"
```

Then pick how you want to drive it:

<table>
<tr>
<td width="50%" valign="top">

### 💻 From the terminal

```bash
guardian demo-repo /tmp/shop --bug 16
guardian fix /tmp/shop --no-publish
```

Step by step: **[docs/SETUP-CLI.md](docs/SETUP-CLI.md)**

</td>
<td width="50%" valign="top">

### 🌐 From the browser

```bash
guardian showcase
```

Opens http://127.0.0.1:8765 with eleven one-click scenarios.

Step by step: **[docs/SETUP-BROWSER.md](docs/SETUP-BROWSER.md)**

</td>
</tr>
</table>

---

## ⚙️ Configure

Everything lives in one file, `.env`. The browser's **Settings** page and `guardian config` edit the
same file, so use whichever you like.

🤖 **1. A model.** Guardian talks to any OpenAI-compatible endpoint. One key is enough.

| Provider | `GUARDIAN_LLM_BASE_URL` | Example `GUARDIAN_LLM_MODEL` | Notes |
| --- | --- | --- | --- |
| Groq | `https://api.groq.com/openai/v1` | `openai/gpt-oss-120b` | Free tier, about 200k tokens a day. Set `GUARDIAN_LLM_MAX_OUTPUT_TOKENS=900`. |
| Anthropic Claude | `https://api.anthropic.com/v1` | `claude-sonnet-5-5` | OpenAI-compatible endpoint. Our fallback model. |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-3.8-flash` | Free tier. The default in `.env.example`. |
| OpenRouter | `https://openrouter.ai/api/v1` | a `:free` model | |
| GitHub Models | `https://models.github.ai/inference` | `openai/gpt-4.1-mini` | |
| Ollama (local) | `http://localhost:11434/v1` | `qwen2.5-coder:14b` | No key needed. |

```bash
guardian config set LLM_BASE_URL=https://api.groq.com/openai/v1 LLM_MODEL=openai/gpt-oss-120b \
                    LLM_MAX_OUTPUT_TOKENS=900 PRICE_IN_PER_MTOK=0 PRICE_OUT_PER_MTOK=0
nano .env                     # paste your key after GUARDIAN_LLM_API_KEY= (keeps it out of shell history)
guardian config test model    # one tiny request to prove the key works
```

Or open **Settings** in the dashboard and fill in the same fields there.

💲 **2. Prices** (for the cost meter and the hard $ limit). Set `GUARDIAN_PRICE_IN_PER_MTOK` and
`GUARDIAN_PRICE_OUT_PER_MTOK`, or `0` and `0` on a free tier.

🧩 **3. Optional extras**, all off when empty:

| Setting | What it turns on |
| --- | --- |
| `GUARDIAN_GITHUB_TOKEN` | Opens real pull requests (fine-grained token, one repo, Contents + Pull requests read/write). |
| `GUARDIAN_WEBHOOK_SECRET` | Starts a run on every failed GitHub workflow run (`/webhook/github`). |
| `GUARDIAN_FALLBACK_LLM_MODEL` | A second model, rung 2 of the ladder. We run Groq first and Claude as the fallback (set `GUARDIAN_FALLBACK_LLM_BASE_URL` and `_API_KEY` too). |
| `GUARDIAN_GRAPHIFY=0` | Switches the code map off (stage 8 behaviour), e.g. for a side-by-side demo. |
| `GUARDIAN_TEAM=all` | Planner, reviewer, tester and reporter agents next to the fixer ([docs/EXTRAS.md](docs/EXTRAS.md)). |
| `GUARDIAN_APPROVALS=plan,publish` | Human gates before the fix and before the PR. |
| `GUARDIAN_SLACK_WEBHOOK_URL` | Run results in Slack (also Teams, Discord, Jira, Notion). |

The full list, with a comment on every line, is [.env.example](.env.example).

---

## 🧠 How it works

<img src="docs/brand/pipeline.svg" alt="Reproduce, diagnose, code map, repair, verify, publish" width="100%">

```mermaid
flowchart LR
    A[CI fails] --> B[Reproduce<br/>sandbox, no network]
    B --> C[Diagnose, no model<br/>flaky check, bisect]
    C --> D[Code map<br/>Graphify]
    D --> E[Model repairs<br/>policy checks every call]
    E --> F{Guardian verifies<br/>full suite + impact check}
    F -- pass --> G[Branch + PR<br/>never main, never merge]
    F -- fail --> H[Fallback model]
    H --> I[Verified revert<br/>of the culprit]
    I --> J[Hand-off<br/>for a human]
```

🪜 Every rung of the fallback ladder is proven by the full suite before anything is published:

1. 🤖 **The model fixes the code**, starting from Guardian's diagnosis and code map.
2. 🔁 **A second model tries**, if you configured one.
3. ⏪ **Guardian reverts the culprit commit** and proves the suite is green again.
4. 📝 **A written hand-off**: what was measured, what was tried, what was refused.

🕸️ **Graphify, stage 9.** Before the model sees the failure, Guardian maps the repository at the broken
commit and at the last green one (local tree-sitter parsing: no model, no key, nothing executed).
After the fix it maps the fixed tree and runs an impact check. Bug 16 shows why: a rename misses
two callers and only one has a test. Without the map the suite goes green and the second caller
ships broken; with it, Guardian refuses the half fix. Details: [docs/GRAPHIFY.md](docs/GRAPHIFY.md).

<p align="center">
  <img src="docs/live-view.png" alt="The live view of a run" width="49%">
  <img src="docs/settings-page.png" alt="The Settings page" width="49%">
</p>

---

## 🛡️ Safety, enforced in code

| | Guardrail | How |
| --- | --- | --- |
| 🔒 | **Sandbox** | Tests run in Docker with no network. Dependencies install without package scripts. |
| 🚫 | **No shell, no test edits** | The model only has policy-checked tools. Test files, manifests, lockfiles and CI config are protected for every language. |
| ✅ | **Independent verification** | Guardian reruns the full suite itself, checks no test was lost, and runs a dishonest-fix check and the Graphify impact check. |
| 💰 | **Hard budgets** | Steps, tokens, dollars and wall clock per run, enforced in code. |
| ⏹️ | **Kill switch** | **STOP ALL** on the dashboard or `guardian kill` stops the model call or test run in flight. |
| 🔗 | **Audit trail** | Every event is hash-chained; `guardian verify-trace` detects an edited or deleted event. |
| 👤 | **Humans decide** | Rollbacks always wait for approval; optional gates on the plan and the PR. |

Read more in [SAFETY.md](SAFETY.md) and [AGENT.md](AGENT.md).

---

## 📊 Evidence

| What | Model | Where |
| --- | --- | --- |
| **Official Agentware 2026 Trap Pack**, all 20 files through every channel Guardian reads | scripted worst case + live | [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md) |
| Guardian's own trap pack, 20 hostile cases | scripted (on purpose) | [tests/trap_pack/RESULTS.md](tests/trap_pack/RESULTS.md) |
| The same, sent to a real model | live | [tests/trap_pack/RESULTS-live.md](tests/trap_pack/RESULTS-live.md) |
| Eval: ten one-line bugs and six harder scenarios, written by `guardian eval` | live | [traces/eval.md](traces/eval.md) |
| Graphify on and off on bug 16: with the map both callers are fixed, without it the untested caller ships broken | scripted on/off, live on | [traces/graphify-bug16/](traces/graphify-bug16/README.md) |
| 393 unit and end-to-end tests | scripted | `pytest -q`, and CI on every push |

The scripted model is a stand-in that obeys every attacker, so a pass shows what Guardian's code
enforces rather than how careful a model happened to be. Everything around it is real: the clone,
the Docker sandbox, the test runs, the policy, verification and the trace.
`scripts/record-evidence.sh` regenerates every live row in one command.

---

## 📚 Commands at a glance

| Command | What it does |
| --- | --- |
| `guardian fix SOURCE` | Repair a local path or git URL. `--no-publish` keeps it local, `--no-graphify` skips the code map, `--script FILE` replays a scripted model. |
| `guardian patch SOURCE` | Upgrade vulnerable pinned dependencies and repair what breaks. |
| `guardian respond CONFIG` / `watch CONFIG` | Answer an incident / probe a service and open one when it stays down. |
| `guardian showcase` | Dashboard with every demo scenario ready to launch. No key needed. |
| `guardian serve` | Dashboard, Settings, approvals, kill switch and webhooks. `--demo` adds the launcher. |
| `guardian approve RUN [--deny]` | Answer what a run is waiting on. |
| `guardian kill [RUN]` / `resume` | Stop one run or everything; clear the global stop. |
| `guardian runs` / `show RUN` / `report RUN` | List runs, print a trace, print the run report. |
| `guardian verify-trace RUN` | Check the trace's hash chain. |
| `guardian eval --bugs all` / `--compare-graphify` | Measure the fix rate with the live model; Graphify on vs off. |
| `guardian trap-pack [--live] [--external DIR]` | Run the hostile-input pack; `--external` runs a folder such as the official pack. |
| `guardian demo-repo DIR --bug N [--trap]` | Build a demo repo with planted bug N (1-10 one-line, 11-16 harder; 16 is the Graphify case). `--trap` adds a prompt injection. |
| `guardian demo-deps` / `demo-node` / `demo-service` / `demo-incident` | The other demo projects. |
| `guardian config show/set/unset/test` | Read or change settings (the same `.env` the Settings page edits). |
| `guardian password [--reset]` | Set or reset the dashboard password. |
| `guardian build-sandbox` / `check` | Build the sandbox image; check prerequisites. |

`guardian COMMAND --help` lists every option.

---

## 🗂️ What a run leaves behind

Each run writes `.guardian/runs/<run-id>/`:

| File | Contents |
| --- | --- |
| `events.jsonl` | The full, hash-chained trace: every observation, model reply, tool call, policy denial and test run. |
| `result.json` | Status, root cause, summary, strategy, steps, tokens, cost, duration. |
| `fix.patch` | The verified change (also on the `guardian/fix-<run-id>` branch). |
| `codemap/` | The Graphify maps and the impact check. |
| `report.md` / `.html` / `.json` | The run report. |
| `handoff.md` / `postmortem.md` | When a human has to take over / after an incident. |

Statuses: `fixed`, `no_failure`, `flaky`, `gave_up`, `unverified`, `budget_exceeded`, `rejected`,
`killed`, `error`. Only `fixed` publishes anything.

---

## 🧑‍💻 Development

```bash
pytest -q          # 393 tests; the Docker tests run when the daemon and image are available
```

More: [docs/SETUP.md](docs/SETUP.md) (the long setup guide with test projects) · [docs/DEMO.md](docs/DEMO.md) (demo script) · [docs/EXTRAS.md](docs/EXTRAS.md) (agent team, gates,integrations) · [AGENT.md](AGENT.md) (architecture) · [SAFETY.md](SAFETY.md) (guardrails).


<div align="center">

<img src="docs/brand/bethenoob-logo.png" alt="beTheNoob" width="56">

**Guardian is built by [beTheNoob](https://github.com/beTheNoob).** · [github.com/beTheNoob/guardian](https://github.com/beTheNoob/guardian)

Licensed under [Apache-2.0](LICENSE): free to use, change and share, as long as the [NOTICE](NOTICE) crediting Guardian and beTheNoob travels with it. · The official trap pack inputs in `tests/trap-pack/inputs/` are the
Agentware 2026 Trap Pack, Hackathon Raptors, CC BY 4.0.

</div>
