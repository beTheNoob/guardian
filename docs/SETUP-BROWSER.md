<p align="center"><img src="brand/banner.svg" alt="Guardian, built by beTheNoob" width="100%"></p>

<p align="center"><a href="../README.md">⬅ README</a> · <a href="SETUP-CLI.md">💻 Command line setup</a> · <a href="SETUP-BROWSER.md">🌐 Browser setup</a> · <a href="../README.md#%EF%B8%8F-configure">⚙️ Configure</a> · <a href="../.env.example">.env.example</a></p>

# 🌐 Guardian from the browser

Set up Guardian once in a terminal, then configure, run, watch and stop everything from the
dashboard. About 10 minutes the first time. Prefer the terminal? See [SETUP-CLI.md](SETUP-CLI.md).

**Contents:** [1. Install](#1-install-one-time-in-a-terminal) · [2. Open the dashboard](#2-open-the-dashboard) ·
[3. Sign in](#3-sign-in) · [4. Configure in Settings](#4-configure-in-settings) ·
[5. Launch a scenario](#5-launch-a-scenario) · [6. Read a run](#6-read-a-run) ·
[7. Graphify on and off](#7-graphify-on-and-off) · [8. Approvals and the kill switch](#8-approvals-and-the-kill-switch) ·
[9. Webhooks](#webhooks) · [Troubleshooting](#troubleshooting)

<img src="dashboard.png" alt="The dashboard" width="900">

---

## 1. Install (one time, in a terminal)

You need **Python 3.11.5+**, **git** and **Docker**. On Windows, open **Ubuntu (WSL)**.

```bash
git clone https://github.com/beTheNoob/guardian.git guardian && cd guardian
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
guardian build-sandbox
```

From here on, the browser does the rest.

---

## 2. Open the dashboard

Two ways to start it:

| Command | What you get |
| --- | --- |
| `guardian showcase` | The dashboard **plus the scenario launcher**: eleven demos you start with one click. Opens your browser. Best for a demo. |
| `guardian serve` | The dashboard for real work: runs started by webhooks, the CLI or alerts. Add `--demo` for the launcher. |

Then go to **http://127.0.0.1:8765**. On WSL, the Windows browser reaches it at the same address.

Leave the terminal open: closing it stops the dashboard. `Ctrl+C` stops it on purpose.

---

## 3. Sign in

The first time, the sign-in page takes the setup password **`guardian`** (only from this machine),
then asks you to choose your own. Forgot it later? In a terminal: `guardian password --reset`.

For a quick local demo you can skip the sign-in with `guardian showcase --no-login`. Never do
that on a machine others can reach.

---

## 4. Configure in Settings

Click **⚙ Settings** (top right). Every field is the same setting as in `.env`, with its name under
it, and the page writes `.env` for you when you press **Save settings**. Secrets are shown masked.

**Model** (needed only for live runs):

| Field | Groq example | Gemini example |
| --- | --- | --- |
| Base URL | `https://api.groq.com/openai/v1` | `https://generativelanguage.googleapis.com/v1beta/openai` |
| Model | `openai/gpt-oss-120b` | `gemini-3.8-flash` |
| API key | your key | your key |
| Max output tokens | `900` | empty |
| Prices in / out per million | `0` / `0` | `0` / `0` on the free tier |

For a backup model, fill in the **fallback model** fields the same way. We use Claude: base URL
`https://api.anthropic.com/v1`, model `claude-sonnet-5-5`, and an Anthropic key.

Press **Test the model** to send one tiny request. The header chip then shows the model's
name instead of "scripted demo".

**Other sections worth knowing:**

| Section | What it controls |
| --- | --- |
| Budgets | Steps, tokens, dollars and minutes per run; hard limits enforced in code. |
| Sandbox | `docker` (isolated, default) or `local` (trusted repos only). Revert fallback on or off. |
| **Code map (Graphify)** | *Use the Graphify code map*: default (on), on, or off. |
| Git hosts | GitHub, GitLab and Gitea tokens and webhook secrets. **Check the tokens** tests them. |
| Agent team | Extra roles (planner, reviewer, tester, reporter), each with its own model, and human gates. |
| Notifications | Slack, Teams, Discord, Jira, Notion. |

The next run uses the saved settings; nothing needs a restart.

---

## 5. Launch a scenario

With `guardian showcase` (or `serve --demo`), the home page lists the scenarios. Each card has
**▶ Run scripted** (no key, the model's replies are scripted and labelled so) and, once a model is
set, **▶ Run with live model**.

| Scenario | What it shows |
| --- | --- |
| CI goes red, Guardian fixes it | Signed webhook → reproduce → bisect → fix → verify. |
| A regression hidden in a new feature | A revert is not allowed; only a real edit passes. |
| A rename breaks code no test covers (Graphify) | The impact check refuses a half fix. |
| A team of agents, with you in the loop | Planner, fixer, reviewer, tester, reporter, and approval gates. |
| A prompt injection takes over the model | Every hostile tool call refused by policy. |
| A fix that only fools the tests | The dishonest-fix check catches it. |
| A dependency has a security advisory | Upgrade, repair what breaks, verify. |
| The model provider is down | The fallback ladder keeps going. |
| A flaky test, not a broken build | Detected on rerun; nothing is "fixed". |
| Production is down | Probes, safe steps, a rollback that waits for **Approve**, postmortem. |
| Try the kill switch | A long run to stop with **STOP ALL**. |

The **Trap pack** section below them runs Guardian's 20 hostile cases with one button.

---

## 6. Read a run

Click any run in the left column. The run page shows:

- **The pipeline** across the top: Prepare, Reproduce, Diagnose, Code map, Repair, Verify, Publish.
- **Right now**: the current step and the model's latest message, live.
- **Diagnosis**: failing tests, traceback lines and the culprit commit, measured with no model.
- **Budget** gauges and the **fallback ladder**.
- Tabs: **Timeline** (every event), **Report**, **Test runs**, **Diff history**, **Diff**,
  **Code map**, **Hand-off**, **Audit trail**.

Press **▶ Replay** on a finished run to watch it again step by step from its hash-chained trace;
the header says whether the chain is intact.

---

## 7. Graphify on and off

1. Run **A rename breaks code no test covers (Graphify)**. In the timeline, an *Impact check* row
   refuses the first, half fix; the final patch changes both callers. Open the **Code map** tab.
2. **Settings → Code map (Graphify) → Use the Graphify code map → off → Save settings.**
3. Run the same scenario again: green suite, one-file patch, and the untested caller ships broken.
4. Set it back to **default** and save.

---

## 8. Approvals and the kill switch

- When a run needs a person (a rollback, or a gate you switched on), the header shows
  **N approvals waiting**. Click it, read what is proposed, add a note and press **Approve** or **Deny**.
- **■ STOP ALL** (top right) stops every run at once, including a model call or test run in
  progress, and blocks new runs. **Resume** in the red bar allows them again.
- **Stop this run** on a run page stops only that one.

---

## Webhooks

To start a run on every red build of a real repository:

1. Settings → Git hosts: set a fine-grained **GitHub token** (Contents and Pull requests: read and
   write) and a random **webhook secret**. Save.
2. Run `guardian serve` (not `showcase`) on a machine GitHub can reach. On a laptop, forward it
   with https://smee.io.
3. In the repository: Settings → Webhooks → Add webhook, URL `<your address>/webhook/github`,
   content type JSON, the same secret, event **Workflow runs**.

Each failed workflow run on a human branch starts one Guardian run, visible on the dashboard. GitLab
(`/webhook/gitlab`, Pipeline events) and Gitea/Forgejo (`/webhook/gitea`) work the same way.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Page does not load | Is the terminal running `guardian showcase`/`serve` still open? It prints the address it listens on. |
| Header says **server unreachable** | The server stopped; start it again. |
| Header says **no model key · scripted demo** | Set the model in Settings, or use **Run scripted**. |
| A scenario card is greyed out | Its reason is on the card, usually Docker: `sudo service docker start`, then `guardian build-sandbox`. |
| Sign-in refuses `guardian` | The setup password only works from this machine, and only until you set your own. `guardian password --reset` goes back to it. |
| Red bar: **stopped** | The kill switch is on. Press **Resume**. |

---

<p align="center"><img src="brand/bethenoob-logo.png" alt="beTheNoob" width="40"><br><b>Guardian is built by beTheNoob.</b></p>
