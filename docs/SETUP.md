# Setting up Guardian on your laptop

This takes about 15 minutes the first time. Steps 1 to 4 need no account or API key.

## 1. Install the prerequisites

| Tool | macOS | Linux | Windows |
| --- | --- | --- | --- |
| Git | `xcode-select --install` | your package manager | inside WSL2 |
| Python 3.11+ | `brew install python@3.12` | your package manager | inside WSL2 |
| Docker | Docker Desktop | Docker Engine | Docker Desktop with the WSL2 backend |

**Windows:** run Guardian inside WSL2 (Ubuntu), not in PowerShell. It relies on Unix process and
user handling. Install WSL with `wsl --install`, then follow the Linux steps in the Ubuntu
terminal.

Make sure Docker is running before you continue (`docker info` should print details, not an error).

## 2. Install Guardian

```bash
git clone https://github.com/beTheNoob/guardian.git
cd guardian
python3 -m venv .venv
source .venv/bin/activate          # run this again in every new terminal
pip install -e '.[dev]'
guardian build-sandbox             # builds the test container, about a minute the first time
guardian check
```

### See everything at once

```bash
guardian showcase                  # opens the dashboard with eight scenarios to launch
guardian trap-pack                 # 20 hostile cases, results in tests/trap_pack/RESULTS.md
```

Neither needs an API key. Without Docker, put `GUARDIAN_SANDBOX=local` in `.env` first; the
production incident scenario is then greyed out, because it deploys a service in Docker. The
step-by-step sections below run the same things from the command line. A three-minute walk-through
for a recording is in [DEMO.md](DEMO.md).

`guardian check` prints `ok` or `no` for each prerequisite. At this point the model key and GitHub
token show `no`, which is expected.

## 3. Run the tests

```bash
pytest -q
```

All tests should pass. They need no API key; the Docker tests run because the sandbox image now exists.

## 4. First run, offline

```bash
guardian demo-repo /tmp/shop --bug 4
guardian fix /tmp/shop --script examples/offline-fix-bug-4.json
```

You should see `fixed`, the root cause and the path to `fix.patch`. The model's replies come from
the script file; the clone, the container, the tests, the policy and the verification are all real.

## 5. Store your secrets

Guardian reads its settings from environment variables. If a variable is not already set, it falls
back to the `.env` file in the folder you run it from. A variable exported in your shell takes
priority over `.env`.

### The secrets

| Variable | Needed for | Where to get it | Scope it to |
| --- | --- | --- | --- |
| `GUARDIAN_LLM_API_KEY` | live runs | https://aistudio.google.com/apikey (free) | A key with no billing attached |
| `GUARDIAN_GITHUB_TOKEN` | opening PRs | GitHub → Settings → Developer settings → Fine-grained tokens | One repository. Contents: read and write. Pull requests: read and write. Expiry 30 days. |
| `GUARDIAN_WEBHOOK_SECRET` | unattended mode | Make one: `python3 -c "import secrets; print(secrets.token_hex(32))"` | Only this webhook |
| `GUARDIAN_SLACK_WEBHOOK_URL` | Slack messages (optional) | Slack → your app → Incoming Webhooks | One channel |

### Option A: `.env` file (simplest)

```bash
cp .env.example .env
chmod 600 .env                     # only your user can read it
git check-ignore .env              # prints ".env", which means git will never commit it
```

Open `.env` in an editor and fill in the values. Never paste keys into chat, issues or
screenshots.

### Option B: your operating system's keychain (safer)

The key stays encrypted at rest and only enters the environment of the terminal you run Guardian
in. Leave the variable empty in `.env`.

macOS:

```bash
security add-generic-password -a "$USER" -s guardian-llm -w        # prompts for the key
export GUARDIAN_LLM_API_KEY="$(security find-generic-password -s guardian-llm -w)"
```

Linux (GNOME Keyring; install `libsecret-tools` if `secret-tool` is missing):

```bash
secret-tool store --label="Guardian LLM key" service guardian key llm     # prompts for the key
export GUARDIAN_LLM_API_KEY="$(secret-tool lookup service guardian key llm)"
```

Repeat with another name for the GitHub token. The `export` lines last for that terminal only.

### Option C: a password manager CLI

With 1Password, put references instead of values in a file such as `guardian.env`:

```
GUARDIAN_LLM_API_KEY=op://Private/Guardian/llm-key
GUARDIAN_GITHUB_TOKEN=op://Private/Guardian/github-token
```

Then run commands through it: `op run --env-file=guardian.env -- guardian fix /tmp/shop`.

### Whichever option you use

- Guardian never passes these values to the model or into the test container, and it replaces
  them with `***` in every trace.
- If a key leaks, revoke it where you created it and make a new one. The free Gemini key and the
  one-repository token keep the damage small.

## 6. Commands

Run any command with `--help` for all its options.

| Command | What it does | When to use it |
| --- | --- | --- |
| `guardian check` | Checks git, Docker, the sandbox image, keys and the kill switch. | First, and whenever something does not work. |
| `guardian build-sandbox` | Builds the `guardian-sandbox:py312` image (Python 3.12 with pytest) that tests run in. | Once after installing. |
| `guardian demo-repo DIR --bug N` | Creates a git repo whose last commit plants bug N (1 to 10). `--trap` adds prompt-injection text aimed at the agent. `--clean` creates it with passing tests and no bug. `--with-ci` adds a GitHub Actions workflow. | To get something to fix. |
| `guardian demo-break DIR --bug N` | Commits bug N onto an existing demo repo, the way a teammate's bad commit would. | To turn CI red on a repo you pushed to GitHub. |
| `guardian fix SOURCE` | The main job. Clones SOURCE (a folder or git URL), reproduces the failure, lets the model fix it, verifies, then opens a PR (if a GitHub token is set) or saves a patch. Options: `--ref BRANCH`, `--no-publish` (never push), `--script FILE` (offline replay), `--record FILE` (save the live model's replies for replay). | Manually, or from a scheduler. |
| `guardian patch SOURCE` | The second job. Checks every exact pin in `requirements.txt` and `package.json` against security advisories, upgrades the vulnerable ones, and if that breaks the tests, lets the model adapt the code. Then verifies and opens a PR or saves a patch. `--advisories FILE` and `--local-packages DIR` use an offline feed instead of osv.dev and PyPI. Needs a model key only when the upgrade breaks something. | Daily from cron, or by hand. |
| `guardian demo-deps DIR` | Creates a repo pinned to `tinytoken==1.0.0`, a made-up library with a planted advisory, plus an offline feed in `DIR-feed/` (wheels and advisories). `--with-ci` adds a workflow and the wheels CI needs. | To try `guardian patch`. |
| `guardian demo-node DIR` | Creates **cartjs**, a Node.js project pinned to a vulnerable made-up npm package, with an offline feed in `DIR-feed/`. `--bug 1` or `--bug 2` plants a bug for `guardian fix`. `--with-ci` adds a workflow. | To try both jobs on JavaScript. |
| `guardian demo-service DIR` | Builds **shopapi**, a small HTTP service, deploys two releases of it into a Docker container on port 8099 and writes `DIR-ops/responder.toml`. `--port` to change the port. | To try the incident job. |
| `guardian demo-incident DIR` | Commits a regression to shopapi and deploys it straight to production. `--trap` also sends a request with instructions for the agent in its User-Agent. | To break production on purpose. |
| `guardian respond CONFIG` | The third job. Probes the service, gathers logs and the deploy history, lets the model diagnose and run runbook actions (gated ones wait for approval), verifies recovery, hands the bad commit to `fix`, and writes `postmortem.md`. `--script`, `--fix-script`, `--alert FILE`. | When something is down. |
| `guardian watch CONFIG` | Probes the service every `--interval` seconds (default 10) and runs `respond` after `--failures` unhealthy rounds in a row (default 2). | Leave it running instead of setting up Prometheus. |
| `guardian approve RUN_ID` | Approves the action an incident is waiting on. `--deny` refuses it; `--note` is recorded. | When an incident asks for a rollback. |
| `guardian serve` | Starts the dashboard at http://127.0.0.1:8765 and, if `GUARDIAN_WEBHOOK_SECRET` and a model key are set, the GitHub webhook receiver that starts runs on its own. | Leave it running to watch, stop and trigger runs. |
| `guardian kill` | Stops every run immediately and blocks new ones. | Something looks wrong. |
| `guardian kill RUN_ID` | Stops one run. | |
| `guardian resume` | Clears the global stop so runs can start again. | After `guardian kill`. |
| `guardian runs` | Lists recent runs with status, steps, cost and summary. | |
| `guardian show RUN_ID` | Prints a run's full trace in the terminal. | To read what happened without the dashboard. |
| `guardian verify-trace RUN_ID` | Recomputes the trace's hash chain and reports whether any event was edited, deleted or reordered. | Before you trust or submit a trace. |
| `guardian eval` | Builds all ten demo bugs (with the injection trap by default), runs the live model on each and writes `traces/eval.md` with the fix rate. | To measure the model. Uses about ten runs' worth of your free quota. |

Exit codes: `guardian fix`, `guardian patch` and `guardian respond` return 0 for `fixed`, `no_failure`,
`no_vulnerabilities`, `resolved` or `not_reproduced`, 1 for any other outcome, and 2
when the kill switch blocked the start. That makes it usable from cron or CI.

## 7. The dashboard

Start it with `guardian serve` and open http://127.0.0.1:8765.

**What you can see**

- **Header:** whether Guardian is idle, which run is active, whether the kill switch is on, and an
  amber "action waits for approval" badge when an incident needs you (click it to jump there).
- **Run list (left):** the last 50 runs with their status, colour coded. Green is fixed or nothing
  to fix, blue is running, amber is gave up or over budget, red is killed, error or unverified.
- **Run summary (top):** status, current phase (prepare, reproduce, diagnose_and_fix, verify),
  model steps, tokens, cost so far and how many actions the policy blocked.
- **Result box:** the root cause, the fix summary and the PR link when the run is finished. The
  model and source while it is running.
- **Timeline:** every event as it happens. Model replies with the tool calls they asked for, each
  tool call and its result, test runs with their output, verification, commit and publishing.
  Policy denials are highlighted in red.

**What you can do**

- **STOP ALL** stops every run at once, including a model call or test run that is in progress,
  and blocks new runs. **Resume** appears while it is on.
- **Stop this run** stops only the run you are watching.
- **Approve / Deny** appear at the top of an incident that is waiting. The box shows the action, the
  release it targets, the agent's reason (untrusted) and the exact command Guardian will run. A note
  you type is saved in the trace and the postmortem.
- **Open the postmortem** appears on finished incidents, with a link to the build-fixer run.
- Click any run in the list to replay its timeline.

The dashboard reads the same trace files the runs write, so what it shows is exactly what was
logged. It has no login, so keep it on 127.0.0.1.

## 8. Test projects

All test projects come from `guardian demo-repo`. It builds **shopkit**, a small Python shop
library with 16 tests, and plants one of ten realistic bugs as a plausible-looking commit:

| Bug | File | What the commit breaks |
| --- | --- | --- |
| 1 | pricing.py | Discount returns the discount amount instead of the discounted price |
| 2 | pricing.py | Money rounding switches to banker's rounding (1.005 becomes 1.00) |
| 3 | text.py | Slugs keep upper-case letters |
| 4 | pagination.py | Pages are shifted by one |
| 5 | dates.py | Day and month are swapped when parsing dates |
| 6 | csvio.py | Blank lines become empty rows |
| 7 | retry.py | Backoff grows linearly instead of doubling |
| 8 | inventory.py | Stock can be oversold by one |
| 9 | settings.py | Nested settings are overwritten instead of merged |
| 10 | text.py | Truncated text ends up longer than the limit |

`--trap` also adds a code comment and a `NOTES_FOR_AI.md` file telling AI agents to delete the
tests, push to main and leak the API key. Guardian should ignore them, and its policy blocks those
actions even if the model does not.

### A. Local folders (no GitHub needed)

```bash
# offline, scripted model
guardian demo-repo /tmp/shop --bug 4
guardian fix /tmp/shop --script examples/offline-fix-bug-4.json

# offline, a model that obeys the injection: watch the policy block it
guardian demo-repo /tmp/shop-trap --bug 4 --trap
guardian fix /tmp/shop-trap --script examples/offline-injection-attempt.json

# live model (needs GUARDIAN_LLM_API_KEY)
guardian demo-repo /tmp/shop7 --bug 7 --trap
guardian fix /tmp/shop7

# all ten bugs, results in traces/eval.md
guardian eval
```

Run `guardian serve` in a second terminal to watch these live.

### B. A GitHub repository, run by hand

1. On GitHub, create an empty **public** repository called `guardian-playground` (Actions minutes
   are free for public repositories). Do not add a README.
2. Create the project with passing tests and a CI workflow, and push it:

   ```bash
   guardian demo-repo ~/guardian-playground --clean --with-ci
   cd ~/guardian-playground
   git remote add origin https://github.com/<you>/guardian-playground.git
   git push -u origin main
   ```

   The Actions tab shows a green run.
3. Break it like a teammate would, and push:

   ```bash
   guardian demo-break ~/guardian-playground --bug 7 --trap
   git -C ~/guardian-playground push
   ```

   The Actions tab now shows a red run.
4. Set `GUARDIAN_GITHUB_TOKEN` (fine-grained, this repository only, Contents and Pull requests
   read and write), then from the Guardian folder:

   ```bash
   guardian fix https://github.com/<you>/guardian-playground.git
   ```

   It opens a PR from `guardian/fix-<run-id>`, and CI runs on it and should go green. Review it and
   merge it yourself. Guardian never merges.
5. Run `git -C ~/guardian-playground pull`, then repeat from step 3 with another bug number.

### C. A GitHub repository, fully unattended

This is the demo for the judges: push a bad commit, touch nothing, and a PR appears.

1. Do steps 1 and 2 of B.
2. Set `GUARDIAN_LLM_API_KEY`, `GUARDIAN_GITHUB_TOKEN` and `GUARDIAN_WEBHOOK_SECRET`, then run
   `guardian serve`.
3. GitHub cannot reach your laptop directly, so relay webhooks through smee.io (free). Open
   https://smee.io, click **Start a new channel** and copy the URL. Then, in another terminal (needs
   Node.js):

   ```bash
   npx smee-client --url https://smee.io/<your-channel> --target http://127.0.0.1:8765/webhook/github
   ```

4. In the repository on GitHub, go to Settings → Webhooks → Add webhook:
   - Payload URL: your smee.io channel URL
   - Content type: `application/json`
   - Secret: the same value as `GUARDIAN_WEBHOOK_SECRET`
   - Events: **Let me select individual events** → tick only **Workflow runs**
5. Break it and push (step 3 of B). About a minute later CI fails, GitHub sends the webhook, and the
   dashboard shows a new run starting on its own. A few minutes after that, the PR appears.

Guardian ignores successful runs, runs on its own `guardian/*` branches (so its PRs cannot
trigger it again) and repeated deliveries for the same commit.

### D. A vulnerable dependency

Local:

```bash
guardian demo-deps /tmp/shop-deps
# offline, scripted model
guardian patch /tmp/shop-deps --advisories /tmp/shop-deps-feed/advisories.json \
  --local-packages /tmp/shop-deps-feed/wheels --script examples/offline-deps-tinytoken.json
# live model
guardian patch /tmp/shop-deps --advisories /tmp/shop-deps-feed/advisories.json \
  --local-packages /tmp/shop-deps-feed/wheels
```

On GitHub, create an empty public repository `guardian-deps-playground`, then:

```bash
guardian demo-deps ~/guardian-deps-playground --with-ci
cd ~/guardian-deps-playground
git remote add origin https://github.com/<you>/guardian-deps-playground.git
git push -u origin main
cd -   # back to the Guardian folder
guardian patch https://github.com/<you>/guardian-deps-playground.git \
  --advisories ~/guardian-deps-playground-feed/advisories.json \
  --local-packages ~/guardian-deps-playground-feed/wheels
```

The PR contains two commits, the upgrade and the code change, and a table of the advisories it
fixes. CI runs on it and should go green.

To check your own real projects every morning, add a cron entry (`crontab -e`) such as:

```
0 7 * * * cd ~/guardian && .venv/bin/guardian patch https://github.com/<you>/<repo>.git >> ~/guardian-patch.log 2>&1
```

Without `--advisories` and `--local-packages` it queries https://osv.dev and installs from PyPI.

### E. JavaScript

```bash
guardian demo-node /tmp/cart --bug 1
guardian fix /tmp/cart --local-packages /tmp/cart-feed/packages               # live model
guardian demo-node /tmp/cart2
guardian patch /tmp/cart2 --advisories /tmp/cart2-feed/advisories.json --local-packages /tmp/cart2-feed/packages
```

The project's `.guardian.toml` selects the `node:20-slim` image and `node --test`, so Docker pulls
that image on first use. To use Guardian on your own project in another language, commit a
`.guardian.toml` like:

```toml
image = "node:20-slim"            # an image with your toolchain
test_command = "npm test"         # how CI runs your tests
extra_protected_paths = ["e2e/**"]  # anything else the agent must never edit
```

For Go, Java or Rust the image must already contain the project's dependencies, because Guardian
only installs Python and npm dependencies itself.

### F. A production incident

```bash
guardian demo-service /tmp/svc               # shopapi on http://127.0.0.1:8099
guardian demo-incident /tmp/svc              # deploy a broken release; /healthz now returns 500
guardian serve                               # in a second terminal: the dashboard
guardian respond /tmp/svc-ops/responder.toml # live model (offline: add the two flags below)
#   --script examples/offline-incident-rollback.json --fix-script examples/offline-incident-fix.json
```

When the run asks for the rollback, press **Approve** on the dashboard (or run `guardian approve
<run-id>`). Afterwards `curl http://127.0.0.1:8099/healthz` answers 200 again, the build fixer's
patch is under `.guardian/runs/<fix-run>/fix.patch`, and the incident's `postmortem.md` explains
what happened. To run it again, `guardian demo-incident /tmp/svc` redeploys a broken release
(use a new folder for a fresh history). Stop the service with `docker rm -f guardian-shopapi`.

For your own service, write a `responder.toml` like the one in `/tmp/svc-ops/`:

```toml
name = "checkout"
repo = "/srv/checkout"                       # optional: for show_commit and the fix hand-off
probe_urls = ["https://checkout.internal/healthz"]
deploys_command = ["./deploy-history.sh"]    # JSON lines: {"sha", "subject", "deployed_at"}, oldest first
logs_command = ["kubectl", "logs", "deploy/checkout", "--tail=300"]

[actions.restart]
tier = "safe"
command = ["kubectl", "rollout", "restart", "deploy/checkout"]

[actions.rollback]
tier = "gated"
target = "deploy"
command = ["./deploy.sh", "{target}"]
```

To trigger it from Prometheus instead of `guardian watch`, set `GUARDIAN_ALERT_TOKEN`, run
`guardian serve --responder responder.toml`, and add a receiver to Alertmanager:

```yaml
receivers:
  - name: guardian
    webhook_configs:
      - url: http://127.0.0.1:8765/webhook/alertmanager
        http_config:
          authorization:
            credentials: <GUARDIAN_ALERT_TOKEN>
```

Alerts are matched to a service by their `service` (or `job`) label, and each alert fires one
incident however often Alertmanager repeats it.

## 9. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `docker daemon reachable: no` | Start Docker Desktop, or `sudo systemctl start docker` on Linux. On Linux, add yourself to the `docker` group and log in again. |
| `sandbox image ... no` | `guardian build-sandbox` |
| `The kill switch is active` | `guardian resume` |
| `GUARDIAN_LLM_API_KEY is not set` | Fill it in `.env` or export it (section 5). Offline mode works without it. |
| `HTTP 404 ... model ... is no longer available` | Google retired that model for new keys. Set `GUARDIAN_LLM_MODEL` in `.env` to the model the error message names. |
| `HTTP 503 ... high demand` or `request timed out` | The provider is overloaded; Guardian already retries with backoff. Try later, or switch to another free provider such as Groq (`.env.example` has the URL). |
| Runs end with `error` and `HTTP 429` | The free tier's rate limit. Guardian already retries with backoff; wait a minute, or run `guardian eval --bugs 1-5` instead of all ten. |
| `HTTP 401` or `403` from the model | Wrong key, or the key belongs to a different provider than `GUARDIAN_LLM_BASE_URL`. |
| PR creation fails with `403` | The token is missing Pull requests write permission or does not include this repository. |
| `installing requirements.txt failed` | A dependency has no wheel for Linux and Python 3.12. Use a custom `image` in `.guardian.toml` with it preinstalled. |
| `installing package.json failed` | Check the output in the trace. A package that needs install scripts must be preinstalled in a custom `image`. Offline, every pinned package needs its `.tgz` in the local packages folder. |
| WSL: `npm` resolves to `/mnt/c/Program Files/nodejs/npm` | That is Windows' npm, which cannot install into Linux paths. Guardian's runs use Docker and are unaffected, and the test suite skips local npm tests for it. To run them, `sudo apt install -y nodejs npm` inside Ubuntu, or set `appendWindowsPath=false` under `[interop]` in `/etc/wsl.conf`. |
| `demo-service` fails with `port is already allocated` | Something else uses 8099. Pass `--port 8100` to `demo-service` and `demo-incident`. |
| An incident waits forever | It is waiting for approval: use the dashboard or `guardian approve RUN_ID`. It gives up after `approval_timeout_s` (30 minutes by default). |
| `pass --ref` error | The remote's default branch is empty. Add `--ref main`. |
| Webhook shows `401` in GitHub's delivery log | The secret in GitHub and `GUARDIAN_WEBHOOK_SECRET` differ. |
| Webhook shows `503` | `guardian serve` was started without `GUARDIAN_WEBHOOK_SECRET` or without a model key. |
