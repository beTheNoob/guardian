# Guardian extras

These features are optional. None of them is needed to run, judge or trust the core job (repair a red build, prove the fix, open a PR). They are off until you configure them.

> **Tested against mocks only:** GitLab, Gitea/Forgejo, Microsoft Teams, Discord, Jira and Notion. The tests check URL paths, auth headers, payload shapes, signatures and that every token stays on its own host, but no real instance has been reached yet. `guardian notify-test` and `guardian config test git` are the quickest checks.

## Agent team, human gates and reports

| Role | Default | Tools | What it does |
| --- | --- | --- | --- |
| planner | off | read-only | Reads the diagnosis and the code, hands the fixer a plan. |
| fixer | **always on** | read + edit + run tests | The stage 4 repair loop. The only role that can change code. |
| reviewer | off | read-only | Reviews the *verified* diff; `request_changes` sends it back to the fixer (`GUARDIAN_REVIEW_ROUNDS`, default 2). |
| tester | off | read-only + run tests | Writes one new regression test. Guardian runs it on the code before the fix (must fail) and after (must pass); only then is it kept. |
| reporter | off | none | Writes the plain-language summary at the top of the run report. |
| incident | **always on** for `respond`/`watch` | runbook actions | The incident responder. |

Turn roles on with `GUARDIAN_TEAM=all` (or a list), or by giving a role a model. Each role can have
its own `GUARDIAN_<ROLE>_MODEL`, `_BASE_URL` and `_API_KEY`; with only a model it shares the main
endpoint. Local endpoints (localhost, LAN addresses, `host.docker.internal`) need no key, and a role
on a different endpoint never receives the main key. A whole team fits in one TOML file:

```bash
ollama pull qwen2.5-coder:14b qwen3:8b deepseek-r1:8b llama3.2:3b
guardian agents-init                 # writes agents.toml from the models Ollama has installed
echo "GUARDIAN_AGENTS_FILE=$PWD/agents.toml" >> .env
guardian agents --check              # each role, its model, local or hosted, and whether it answers
```

`examples/agents.ollama.toml` is a fully local team; `examples/agents.mixed.toml` puts the fixer on a
hosted model and the reading roles on local ones.

**Human gates.** `GUARDIAN_APPROVALS=plan,publish` (or `--approve plan,publish` on `fix`/`patch`):

- `plan`: before any edit, a person sees the planner's plan (or Guardian's measured diagnosis when
  there is no planner) and approves or rejects it. A note on the approval reaches the fixer as
  guidance.
- `publish`: after verification, review and the regression test, a person sees the summary and the
  diff and decides whether it is committed and the PR opened. Declined changes are kept as
  `rejected.patch`.

Answer from the dashboard card or `guardian approve RUN [--deny] [--note ...]`. No answer within
`GUARDIAN_APPROVAL_TIMEOUT_S` (default 30 minutes) counts as a no. Time spent waiting is not charged
to the run's time budget.

**What the model cannot do, however the team is set up.** Helper roles get only read tools; a call
to any other tool is refused and logged as `role.tools`. The reviewer can send work back, never wave
a failing change through: it only sees changes Guardian already verified. A helper role that fails
(a local server down, a model that never decides) is logged and skipped; the run carries on with the
fixer and Guardian's own checks. All roles share the run's budget; unless `GUARDIAN_MAX_STEPS` is set,
each planner, reviewer or tester adds 8 steps to it.

**Reports.** Every run (fix, deps, incident) writes `report.md`, `report.html` and `report.json`:
outcome, next step, the team with each role's model, calls, tokens and cost, a phase timeline, the
measured diagnosis, the plan, the repair ladder, review rounds, the regression test with its
before/after counts, human decisions with who, note and wait time, every test run and verification,
changed files, policy refusals, budget use and the trace-integrity check. Only the summary at the
top comes from a model (the reporter), and it says so. `guardian report RUN` prints it (`--rebuild`
for runs from before stage 5), the dashboard has a Report tab, and `guardian report --all` writes
`.guardian/reports/SUMMARY.md` and `summary.html` across all runs (also at `/reports/summary`).


## Configure it in the browser

`guardian serve` (and `guardian showcase`) asks you to sign in. The first time, use the setup
password **`guardian`** from the same machine; Guardian then makes you choose your own (at least
10 characters), and the setup password stops working. After that, **⚙ Settings** in the top bar has
everything: the main model and a fallback, which helper agents run and the human gates, a model per
role, budgets and the sandbox, GitHub / GitLab / Gitea tokens and webhook secrets, Slack, Teams,
Discord, Jira and Notion, plus your password. Each section has a **Test** button that checks the
saved values against the real service (the model list, a test message, each token's user).

Saving writes to the same `.env` the CLI reads and applies to the running server at once: the next
run uses the new settings, a run already going keeps the ones it started with. Secrets are never
sent back to the browser; the page only shows that one is set and its last four characters. A value
Guardian would refuse at start-up is refused on save, and nothing is written.

The terminal does the same: `guardian config show [section]`, `guardian config set LLM_MODEL=gpt-4o
TEAM=all`, `guardian config unset KEY`, `guardian config test model|git|notify`, and
`guardian password` (`--reset` returns to the setup password if you forget yours). The setup
password can be changed before first use with `GUARDIAN_SETUP_PASSWORD`. Sessions last 12 hours;
changing the password signs out every browser; five wrong passwords lock that address out for a
minute. Webhooks keep their own secrets, and **STOP ALL** works without signing in.
`--no-login` turns sign-in off, and is refused on anything but 127.0.0.1.


## GitLab, Gitea, notifications and the live view

**Any git host to clone; GitHub, GitLab and Gitea to publish.** Guardian clones any git URL or local
path. To push the fix and open a merge or pull request it talks to the host's API:

| Host | Settings | Opens | Webhook |
| --- | --- | --- | --- |
| GitHub / GitHub Enterprise | `GUARDIAN_GITHUB_TOKEN` (`GUARDIAN_GITHUB_URL` for Enterprise) | pull request | `/webhook/github` (Workflow runs) |
| GitLab.com or self-managed | `GUARDIAN_GITLAB_TOKEN`, `GUARDIAN_GITLAB_URL` | merge request | `/webhook/gitlab` (Pipeline events, secret token) |
| Gitea, Forgejo, Codeberg | `GUARDIAN_GITEA_URL`, `GUARDIAN_GITEA_TOKEN` | pull request | `/webhook/gitea` (Status or Workflow run events, secret) |

A token is only sent to the host it was set for, matched exactly: a repository anywhere else is
cloned without credentials, and an SSH URL uses your own keys. A webhook delivery that names a
repository on another host is refused. Guardian never merges and never pushes to the base branch.

**Notifications.** Set any of these and every run end (and every approval request) is posted there:
Slack, Microsoft Teams (Workflows or incoming webhook, as an Adaptive Card), Discord, or any URL as
signed JSON (`X-Guardian-Signature: sha256=...`). With Jira or Notion set, a run that ends with a
hand-off opens a ticket (or a database page) with the summary, root cause and links; add `fixed` to
`GUARDIAN_TICKETS_ON` to record fixes too. `GUARDIAN_NOTIFY_EVENTS` picks what is sent
(`finished`, `failed`, `fixed`, `approval`). Every message is redacted like the trace, the channels
that accepted it are recorded in the trace (`notify.sent`), and a channel that fails never changes
the result. `guardian notify-test` sends a test message to each channel and says which accepted it.
Skype for Business is retired; use Teams.

**Live view.** While a run is going, the dashboard shows the model's reply as it is written (role,
model, the text, the tools it is starting to call) and a **Live diff** tab with the working tree
after every edit. Text streams from any OpenAI-compatible server that supports `stream: true`
(OpenAI, Groq, Ollama, LM Studio, vLLM, llama.cpp); a server that refuses streaming is asked the
plain way from then on and shows whole replies. `GUARDIAN_LLM_STREAM=off` turns streaming off. The
live text is a scratch file (`live.json`), redacted, and not part of the evidence; the finished
reply still goes into the hash-chained trace.

