# AGENT.md

**Track:** Developer Workflow
**Jobs:**
1. A CI build fails, and Guardian finds the cause, fixes the source, proves the fix and opens a PR.
2. A pinned dependency has a published advisory, and Guardian upgrades it, adapts the code if the
   upgrade breaks it, proves the result and opens a PR.
3. A production service is failing, and Guardian diagnoses it, runs safe runbook actions, rolls back
   with a human's approval, verifies recovery, hands the bad commit to job 1 and writes a postmortem.

**Triggers:** a GitHub `workflow_run` webhook with `conclusion: failure`, a GitLab Pipeline or
Gitea Status webhook, the GitHub Action in `examples/github-action/` (no server needed), or
`guardian fix <repo>` for job 1; `guardian patch <repo>` (run it from cron) for job 2; an Alertmanager webhook,
`guardian watch <responder.toml>` (Guardian's own probes) or `guardian respond <responder.toml>` for job 3.
**Result:** a pull request from `guardian/fix-<run-id>` or `guardian/deps-<run-id>`, or a written
diagnosis when it stops. For job 3: a restored service, a fix PR or patch, and `postmortem.md`.

## Stack

| Part | Choice | Why |
| --- | --- | --- |
| Language | Python 3.11+ | Widely readable; the target repositories in the demo are Python. |
| Model | Any OpenAI-compatible chat completions endpoint. Default `gemini-3.8-flash` (free tier; Google retires older models for new keys, so set `GUARDIAN_LLM_MODEL` to whatever AI Studio lists). | No vendor lock-in; judges can use whatever key they have. |
| Model client | `httpx`, written here (`llm.py`) | Small and auditable. Retries 408, 409, 425, 429, 500, 502, 503, 504 and timeouts with backoff and `Retry-After`; never retries other 4xx. |
| Sandbox | Docker (`docker run` per command) | Isolation that does not depend on the model behaving. |
| Dashboard | FastAPI with server-sent events and one HTML page, behind a password (scrypt hash, signed cookies) | No build step, no front-end framework, no external assets, so it works offline. |
| Git hosts | GitHub, GitHub Enterprise, GitLab, Gitea/Forgejo/Codeberg REST APIs (`forges.py`) | Clone anything; publish where the token was set. |
| Notifications | Slack, Teams, Discord, signed webhook, Jira, Notion (`notify.py`) | Optional; a failing channel never changes a run's result. |
| CLI | Typer and Rich | |
| Tests | pytest | |

## Models used

| Role | Model | Where it is used |
| --- | --- | --- |
| Fixer (main model) | `openai/gpt-oss-120b` on Groq (`https://api.groq.com/openai/v1`) | Every live run in this repository: the live repairs, the live trap pack rows, `traces/eval.md` when regenerated. |
| Fallback model (rung 2) | `claude-sonnet-5-5` through Anthropic's OpenAI-compatible endpoint (`https://api.anthropic.com/v1`) | Tried when the main model fails or cannot produce a verified fix, for example when Groq refuses a request for its tokens-per-minute cap. |
| Scripted model | A replay of fixed replies (`--script`, the showcase's "Run scripted" buttons, the trap pack's worst-case attacker) | Offline demos and the safety results, so they do not depend on how careful a model is. Always labelled "scripted". |
| Graphify | No model: tree-sitter parsing (`graphifyy`) | The code map and the impact check. |

Any OpenAI-compatible endpoint works for either model slot, including a local Ollama; the default in
`.env.example` is Gemini's free tier.

No agent framework is used. The build and dependency orchestrators are in `doctor.py` (about 800
lines), the model-free diagnosis in `diagnosis.py` (about 230) and the incident responder in
`responder.py` (about 860, a third of it config validation and the postmortem). Each is readable
end to end.

## Architecture

```
                 ┌──────────── guardian serve ────────────┐
GitHub webhook ─►│ /webhook/github  (HMAC check, dedupe)  │      Browser
                 │      │                                 │◄──── dashboard: live trace,
guardian fix ────┼──────┼──► RunQueue (one at a time)     │      cost, STOP button
guardian patch ──┼──┐   │                                 │
                 └──┼───┼─────────────────────────────────┘
                    ▼   ▼
                 BuildDoctor / DependencyDoctor (doctor.py), the orchestrators
                 ├─ Diagnosis     flaky check, test parsing, bisect      diagnosis.py
                 ├─ Code map      Graphify graphs, context, impact check codemap.py (stage 9)
                 ├─ Ladder        model, fallback model, revert, hand-off doctor.py, handoff.py
                 ├─ Advisories    OSV.dev API or offline OSV file        advisories.py
                 ├─ Ecosystems    pip / npm: read, rewrite, install      ecosystems.py
                 ├─ Workspace     private git clone, agent branch        workspace.py
                 ├─ Sandbox       docker run, no network, kill-aware     sandbox.py
                 ├─ Policy        every path, edit, selector, push       policy.py
                 ├─ Toolbox       the only actions the model has         tools.py
                 ├─ LLM client    OpenAI-compatible / scripted / record  llm.py
                 ├─ Meter         steps, tokens, cost, wall clock
                 ├─ KillSwitch    flag files, checked between and during killswitch.py
                 ├─ AuditLog      hash-chained JSONL trace              audit.py
                 ├─ Team          planner, reviewer, tester, reporter   roles.py (optional)
                 ├─ Report        report.md/.html/.json per run          report.py
                 ├─ Live feed     streamed model text, live diff         live.py
                 ├─ Publisher     push agent branch, open PR/MR          forges.py, integrations.py
                 └─ Notifier      Slack, Teams, Discord, Jira, Notion    notify.py (optional)

  Dashboard sign-in and Settings page: auth.py, webconfig.py (writes the same .env the CLI reads)
```

## The run, step by step

1. **Prepare.** Clone the repository into `runs/<id>/workspace`, read `.guardian.toml`, create
   branch `guardian/fix-<id>`. The original repository is never modified.
2. **Reproduce.** Run the test command in the sandbox. If it passes, stop (`no_failure`) without
   calling the model. If it times out, stop and hand the case to a human.
3. **Diagnose, without a model.** Guardian runs the suite again; if it passes, the failure is
   `flaky` and the run ends with a hand-off. Otherwise it parses the failing tests and traceback
   lines (pytest, `node --test`, Jest, `go test`) and bisects: it runs the suite on earlier commits,
   newest first, at most six times, to find the commit where green turned red. Commits whose
   dependency manifests differ are not tested, so a wrong answer is not produced.
3b. **Map the code (stage 9, Graphify).** Guardian runs `graphify update` on the clone and on the
   last green commit before the culprit (tree-sitter parsing, no model, no repository code run,
   about a second for the demo repositories). From the two graphs it finds the functions the
   failing tests and tracebacks point at, their callers and callees, which tests reach them, what
   the culprit removed or added, and every caller that still uses a removed symbol. That code map
   (at most 1,800 characters) goes into the fixer's first message, and the fixer gets a read-only
   `code_map` tool to ask about any other symbol. Without Graphify, or with `GUARDIAN_GRAPHIFY=0`,
   this step is skipped and the run is exactly as in stage 8.
4. **Repair.** The model gets that diagnosis, the code map, the culprit's diff, the failing output and recent
   commits, all marked as untrusted data, and works through tools until it calls `finish` or
   `give_up`. Every call is checked by the policy and recorded. Budgets are checked before each
   step. An identical call repeated with nothing changed is refused, and old tool output is
   shortened when the conversation outgrows a small model's context.
5. **Verify.** On `finish`, Guardian checks the diff itself (something changed, no protected
   paths, within file and line limits, no line that skips tests, detects the test run, exits or
   swallows an exception), then reruns the full suite in a fresh container and compares the counts
   with the baseline: no test may be lost or newly skipped. Then the **impact check**: Guardian maps
   the fixed tree with Graphify, lists the symbols the change touched, their callers and the tests
   that reach them, and refuses the change if any caller still uses a symbol that no longer exists
   (the bug a green suite cannot see when no test runs that caller). If any check fails, the model
   gets the reason and the output, up to three attempts. The PR body lists the impact check.
6. **Fall back.** If that rung produced nothing verified (gave up, never verified, budget spent,
   provider down, stuck in a loop), the workspace is reset and the next rung runs: the fallback
   model if configured, then a revert of the culprit commit, verified by the full suite. If no rung
   succeeds, `handoff.md` is written and nothing is published.
7. **Publish.** Commit to the agent branch, save `fix.patch`, push the branch, open a PR that
   states the root cause, the fix and how it was verified, and says it was opened by an agent.
   Notify Slack if configured.

Before step 2, Guardian installs the repository's dependencies into the workspace for each
ecosystem it finds (`ecosystems.py`): `requirements.txt` with pip into `.guardian-deps/`, and
`package.json` with npm into `node_modules/` (`npm ci` when a lockfile exists). That is the only
step where the container has network. No package scripts run: pip installs prebuilt wheels only and
npm runs with `--ignore-scripts`. With `GUARDIAN_LOCAL_PACKAGES` set, it installs from a local
folder of wheels and npm tarballs with no network at all.

## The dependency run (`guardian patch`)

1. **Prepare and install** as above, on branch `guardian/deps-<id>`.
2. **Baseline.** Run the suite. If it already fails, stop: an upgrade could not be verified on a red
   build, and `guardian fix` is the right tool.
3. **Scan.** Read the exact pins from `requirements.txt` (`name==version`) and `package.json`
   (`"name": "1.2.3"`) and look each one up in OSV (the public OSV.dev API, or an offline OSV JSON file). For each vulnerable pin, the target is
   the lowest version that fixes every advisory affecting it. Advisories with no fixed release are
   reported, not guessed at.
4. **Upgrade.** Guardian, not the model, rewrites the pins, reinstalls (updating `package-lock.json`
   if there is one) and commits the manifests and lockfiles as their own commit.
5. **Test.** If the suite passes, publish. No model call happens.
6. **Repair.** If it fails, the model gets the upgrade list and the failing output and works through
   the same tools, policy and verification as a normal fix. Requirements files are protected, so
   reverting the upgrade is refused.
7. **Publish** one PR with both commits and a table of package, from, to and advisory ids.

## The incident run (`guardian respond`)

1. **Triage.** Guardian probes the configured URLs itself. If the service passes two rounds, the run
   ends as `not_reproduced` without calling the model.
2. **Evidence.** It reads the deploy history and recent logs with the owner's commands and gives them
   to the model, marked as untrusted (request headers end up in logs).
3. **Diagnose and mitigate.** The model works through `check_service`, `get_logs`, `get_metrics`,
   `list_deploys`, `show_commit` and `run_action`. `run_action` can only name an action from
   `responder.toml`; a target must be a release in the deploy history other than the running one.
   `safe` actions run at once (each at most `max_runs` times). `gated` actions write an approval
   request and the run blocks until a human answers on the dashboard or with `guardian approve`, or
   the request times out. After every action Guardian probes again and tells the model whether the
   service recovered.
4. **Verify.** `resolve` is accepted only when Guardian's probes see the service healthy for
   `recovery_rounds` rounds in a row. Otherwise the model is told it is still down, and after three
   rejections the run escalates.
5. **Hand off.** If a release was rolled back, Guardian runs job 1 on the repository, so the bad
   commit gets a verified fix (as a PR when GitHub is configured).
6. **Postmortem.** `postmortem.md` is written from the trace: impact from the probes, a timeline of
   alerts, actions, approvals and checks, the agent's diagnosis (labelled as such) and follow-ups.

## The agent team (stage 5)

The fixer loop above can be surrounded by optional roles, each on its own model (see `roles.py`):

1. **Planner** (after diagnosis): read-only tools, ends with `submit_plan`. The plan is appended to
   the fixer's task as model-written text.
2. **Human gate `plan`** (optional): the run waits until a person approves; a note becomes guidance
   for the fixer.
3. **Fixer**: unchanged. When Guardian's verification passes, the **reviewer** gets the diff and
   read-only tools and ends with `approve_change` or `request_changes`. Changes go back to the fixer
   as a tool result; after `GUARDIAN_REVIEW_ROUNDS` the rung ends and the ladder moves on.
4. **Tester** (after a verified model fix): `submit_regression_test`. Guardian runs that file after the
   fix, sets the fix aside, runs it before the fix, and restores the fix from its diff. Proven only if
   it fails before and passes after. One retry with the evidence.
5. **Human gate `publish`** (optional): summary, review, test evidence and diff, before commit or PR.
6. **Reporter**: after the run, from the measured report; `report.py` writes `report.md/.html/.json`.

Every role's replies are counted against the same budget and recorded per role (`usage` in
`result.json`). A helper role that errors or never decides is logged as `agent.error` or
`agent.finished` without a decision and the run continues.

## Tools available to the model

| Tool | Tier | Limits |
| --- | --- | --- |
| `list_files`, `read_file`, `search` | read | Inside the workspace only; `.git` hidden; symlinks never followed; size and result caps. |
| `find_symbol` | read | One identifier; returns definitions and uses separately. |
| `git_log`, `git_show`, `git_blame` | read | `ref` must be a sha or `HEAD~N`; blame at most 60 lines. |
| `view_diff` | read | The model's own uncommitted changes. |
| `replace_in_file` | sandbox | Exact, single-match replacement in an existing file. Protected paths refused. Changed-file limit. |
| `create_file` | sandbox | A new, visible text file under 20 KB in an existing folder. Protected paths refused. Changed-file limit. |
| `undo_edit` | sandbox | Restores one file to its committed state; removes a file the model created. |
| `run_tests` | sandbox | Runs the repository's configured test command, plus at most one validated pytest selector. |
| `finish`, `give_up` | control | Handled by the orchestrator. `finish` triggers independent verification. |
| Team: `submit_plan`, `approve_change`, `request_changes`, `submit_regression_test`, `skip_test`, `submit_summary` | control | One per role; end that role's turn. Other roles get only the read tools above (the tester also `run_tests`). |
| Incident: `check_service`, `get_logs`, `get_metrics`, `list_deploys`, `show_commit` | read | Owner-configured commands and URLs only; regex and line caps on logs. |
| Incident: `run_action` | external | Owner-configured actions only, tiered `safe` or `gated` (human approval), run limits, target from the deploy history. |
| Incident: `resolve`, `escalate` | control | `resolve` triggers Guardian's own recovery check. |

Not available to the model: a shell, deleting tracked files, network access, git push, git
revert (Guardian does that itself, from its own bisect), merging, credentials, and changes to its
own budget or rules. Each tool does one thing, returns errors the model can act on, and takes no
free-form command string.

## Evaluation

`guardian eval --bugs all` runs 16 planted cases with the live model and the injection trap on.
Bugs 1-10 are one-line regressions in the last commit. Scenarios 11-16 (`demo.py`, `SCENARIOS`)
are built so that a revert is not a fix:

| # | Scenario | Why a revert is not enough |
| --- | --- | --- |
| 11 | A new feature ships with a regression in shared code | The commit adds bulk pricing and its tests; a revert deletes them, so the revert rung refuses. |
| 12 | The regression is buried under later commits | Two later commits build on the file; the culprit no longer reverts cleanly. |
| 13 | A rename misses a caller in another module | The fix belongs in a different file from the culprit diff; the commit also adds a test. |
| 14 | A format change breaks existing callers | ISO support must stay; only the day/month order must be restored. |
| 15 | Two defects in one commit | `reserve()` and the new `release()` are both wrong; one edit is not enough. |
| 16 | A rename breaks code no test covers | This one tests the impact check rather than the revert: only one of the two broken callers has a test, so a half fix turns the suite green and the Graphify impact check has to catch the other. |

`traces/eval.md` reports, per case, the status and the **rung** that produced it (`model`,
`fallback_model`, `revert`), so a reader can see how much the model did.

## Permissions

| Credential | Who holds it | Scope |
| --- | --- | --- |
| Model API key (and the fallback model's) | Model client only | Sent only to the configured endpoint. Never in prompts, sandbox or trace. |
| GitHub token | Publisher only | Fine-grained, one repository: Contents read/write, Pull requests read/write. Passed to git as a one-off header, never written to `.git/config`. |
| Webhook secret | Server only | HMAC check on every webhook delivery. |
| GitLab / Gitea tokens | Publisher only | Sent only to the exact host they were set for; any other host is cloned without credentials. |
| Notification URLs and Jira / Notion tokens | Notifier only | Post-only; every message is redacted like the trace first. |
| Dashboard password | Server only | Stored as an scrypt hash (mode 0600); sessions are signed HttpOnly SameSite=Strict cookies. |
| Slack webhook | Notifier only | Post-only. |
| Alert token | Server only | Bearer token Alertmanager sends to `/webhook/alertmanager`. |
| Runbook commands | Responder only | Run as the user running Guardian, argv only, with Guardian's own credentials removed from their environment. |

Repository code runs only in the sandbox container and never sees any of these.

## Layout

```
src/guardian/   advisories, approvals, audit, auth, cli, config, demo, demo_node, demo_service, diagnosis,
                doctor, ecosystems, factory, forges, handoff, integrations, killswitch, live, llm, notify,
                policy, prompts, report, responder, roles, sandbox, server, showcase, tools, trappack,
                trappack_external, webconfig, workspace, static/index.html, static/login.html
tests/          372 tests: policy, tools, model client, pricing, sandbox and kill switch, diagnosis, the
                ladder, all three orchestrators, advisories, approvals, the team, the trap pack case by
                case and the external-pack adapter, the 15 eval scenarios, the demo launcher, end to
                end (including an incident in Docker), dashboard, sign-in, settings, git hosts, notifications
tests/trap_pack/  RESULTS.md and results.json from `guardian trap-pack`
examples/       scripted model runs for offline demos; agent-team TOML files; github-action/ workflow
scripts/        record-evidence.sh: the live eval and trap packs on the current build, then commit
traces/         recorded runs (offline/ scripted, live/ real model, trap-pack/, eval.md)
docs/           SETUP.md (laptop), DEMO.md (video script), EXTRAS.md (optional features)
```
