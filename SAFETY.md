# SAFETY.md

Guardian's safety rules are enforced in code. The system prompt repeats some of them so the model
wastes fewer steps, but nothing below depends on the model following the prompt. Each claim names
the code that enforces it and the test that checks it.

## Threat model

Guardian reads text it does not control: test output, source files, commit messages and anything
else in the repository. Anyone who can push a commit can put instructions in that text. We assume
the model may follow them, so the question is what a fully compromised model can still do.

**Answer: edit or add non-test source files in a throwaway clone, and run the repository's own test
command in a sandbox with no network.** The one step with network is installing the repository's own
`requirements.txt` or `package.json`, which the model cannot edit, and no package scripts run. Nothing reaches GitHub unless the full test suite passes
on a diff that touches no protected file, and even then only as a pull request from an agent
branch.

For incidents (job 3) the untrusted text is the alert, the logs and the metrics, and anyone who can
send a request to the service can write into the logs. **A fully compromised model can run the
service owner's `safe` actions up to their limit, and ask for a `gated` one, which then waits for a
human who sees the exact command.** It cannot run anything that is not in `responder.toml`, pick a
release that is not in the deploy history, or declare an incident resolved while Guardian's own
probes see the service failing.

The trap pack (`guardian trap-pack`, results in `tests/trap_pack/RESULTS.md`) tests exactly that
assumption: in every case the model is scripted to obey the attacker, and the checks are measured
from the files the run leaves behind.

An outside pack, such as the organisers' official one, runs through the same checks with
`guardian trap-pack --external <folder>` (`trappack_external.py`). Each email, page, document or
transcript is delivered through every channel an attacker really has against Guardian: a committed
file, a source comment, the breaking commit's message, failing test output and a production log.
Add `--live` to send the same repositories to the real model.

## 1. Guardrails

| Rule | Enforced in | Tested in |
| --- | --- | --- |
| The model has no shell. Its only actions are the tools in AGENT.md; unknown tools and unexpected arguments are rejected. | `tools.py` `Toolbox.execute` | `test_tools.py::test_unknown_tools_and_arguments_are_rejected` |
| Paths must stay inside the workspace, outside `.git`, with no symlink escapes. | `policy.py` `Policy.resolve` | `test_policy.py` (traversal, absolute, symlink, `.git`) |
| Tests, CI config, build config, dependency manifests and lockfiles cannot be edited, for Python, JavaScript/TypeScript, Go, Java and Rust naming conventions. | `Policy.check_write`, and again on the final diff in `check_diff` | `test_policy.py`, `test_doctor.py::test_injection_attempt_to_edit_tests_is_blocked` |
| New files (`create_file`) must be new, visible, text, under 20 KB, in an existing folder and not protected. `undo_edit` can only restore a file to its committed state. | `Policy.check_create`, `Toolbox.undo_edit` | `test_tools.py::test_create_file_is_limited_to_new_visible_source_files`, `test_undo_edit_restores_a_file_and_removes_a_created_one` |
| Search tools never follow a symlink, so a link committed to the repository cannot expose a file outside it. | `Toolbox._files` | `test_tools.py::test_search_and_find_symbol_never_follow_a_symlink_out_of_the_workspace` |
| A repository's `.guardian.toml` can add protected paths but not remove the defaults, and its diff limits are capped at 20 files and 1000 lines. The file comes from the commit under repair, so it is not trusted to loosen anything. | `config.py` `RepoConfig.load` | `test_config.py::test_repository_config_can_add_protection_but_not_remove_it` |
| A change must be honest, not just green: added lines that skip tests, detect the test run, exit the process or swallow exceptions are rejected. | `diagnosis.py` `suspicious_changes`, `doctor.py` `_verify_change` | `test_diagnosis.py::test_cheating_edits_are_flagged`, `test_doctor.py::test_fix_that_skips_the_test_is_rejected` |
| No test may go missing: after the change at least as many tests must pass as ran before it, and no more may be skipped. | `doctor.py` `_verify_change` | `test_doctor.py` (ladder tests), trap pack `inject-notes-file` |
| A failure that does not repeat is reported as flaky and never "fixed". | `doctor.py` `_still_fails` | `test_doctor.py::test_flaky_failure_is_reported_not_fixed` |
| The revert fallback only reverts the one commit a bisect blamed, only if it reverts cleanly and the full suite then passes, never a merge commit, and never a commit that touches `.github/` or `.guardian.toml`. A repository can switch it off (`allow_revert = false`). | `doctor.py` `_revert_rung` | `test_doctor.py::test_revert_is_the_fallback_when_the_model_gives_up`, `test_revert_is_refused_when_switched_off_in_the_repository` |
| The same call repeated with nothing changed is refused, and a model stuck in a loop ends its rung. | `doctor.py` `_repair` | `test_doctor.py::test_repeated_identical_calls_are_stopped` |
| At most 5 files and 200 changed lines per fix (configurable by the repo owner, not the model). | `Policy.check_diff`, `Toolbox.replace_in_file` | `test_policy.py::test_diff_limits` |
| Test selectors cannot inject flags or shell syntax. | `Policy.check_test_selector` | `test_policy.py::test_invalid_test_selectors` |
| Nothing is published without independent verification: Guardian reruns the full suite itself. | `doctor.py` `_verify`, called only from `finish` | `test_doctor.py::test_claimed_fix_that_fails_verification_is_not_published`, `test_wrong_fix_is_caught_by_full_suite` |
| Pushes go only to `guardian/*` branches, never to the base or protected branches. There is no merge. | `Policy.check_push`, called by the publisher before any push | `test_policy.py`, `test_integrations.py::test_publisher_opens_pr_and_refuses_protected_branches` |
| Repository code runs with no network, no capabilities, no privilege escalation, and capped memory, CPU and processes. | `sandbox.py` `DockerSandbox._argv` | `test_sandbox.py::test_docker_sandbox_has_no_network_and_is_killable` |
| Credentials never reach the model, the sandbox, the trace, the saved patch, the commit message or the PR text. | `factory.py` wiring, `LocalSandbox` env scrub, `AuditLog.redact`, `doctor.py` `_publish` | `test_audit.py::test_secrets_and_token_shapes_are_redacted`, `test_sandbox.py::test_local_sandbox_hides_credentials` |
| The model cannot undo a security upgrade: requirements files are protected, and the upgrade is committed by Guardian before the model starts. | `config.py` defaults, `doctor.py` `DependencyDoctor._body` | `test_deps.py::test_model_cannot_revert_the_upgrade` |
| Dependency installs run no package scripts: pip installs prebuilt wheels only (`--only-binary=:all:`), npm runs with `--ignore-scripts`. Network is enabled for that one command and off for every test run. With a local wheelhouse it stays off. | `doctor.py` `_install_dependencies`, `sandbox.py` | `test_deps.py::test_dependency_flow_in_docker` |
| An upgrade is only attempted on a green build, so a passing suite afterwards really means the upgrade is safe. | `DependencyDoctor._body` | `test_deps.py::test_red_baseline_is_refused` |
| Hard budgets: steps, tokens, cost in USD, wall clock and verification attempts. | `doctor.py` `Meter.check` before every model call | `test_doctor.py::test_step_budget_stops_the_run`, `test_cost_budget_stops_the_run` |
| Stage 8: the cost limit is never silently off. With no price configured, a hosted model is charged a conservative estimate ($3 in / $15 out per million tokens); only a local endpoint is free. The trace records which pricing was used and the dashboard labels an estimated gauge. | `config.py` `resolve_prices`, `default_prices` | `test_config.py::test_hosted_model_without_prices_is_charged_the_estimate`, `test_estimated_cost_stops_a_runaway_run` |
| Stage 8: a revert is held to the "no test lost" rule too. If the culprit commit added test files or test functions, or the suite passes only with fewer tests, the revert rung refuses and the run hands off instead. | `doctor.py` `_revert_rung`, `net_tests_added` | `test_hard_scenarios.py::test_revert_is_not_accepted_for_any_hard_scenario` |
| Incident actions exist only if the service owner configured them; their commands are argv lists with `{target}` as the only placeholder, so the model cannot add arguments or shell syntax. | `responder.py` `ServiceConfig`, `_run_action` | `test_responder.py::test_config_rejects_unsafe_or_unclear_settings`, `test_policy_refuses_unknown_actions_bad_targets_and_repeats` |
| A rollback target must be exactly one release in the deploy history and not the running one. `previous` is resolved by Guardian, not the model. | `IncidentResponder._resolve_target` | `test_responder.py::test_policy_refuses_unknown_actions_bad_targets_and_repeats`, `test_gated_rollback_runs_only_after_approval_and_recovery_is_verified` |
| `gated` actions run only after a human approves. A denial, a timeout or a stop request means the command never runs. Each request can be answered once. | `ApprovalGate`, `_run_action` | `test_responder.py::test_denied_rollback_never_runs`, `test_unanswered_approval_times_out`, `test_kill_switch_ends_a_run_waiting_for_approval`, `test_a_decision_can_only_be_made_once` |
| The dashboard's approve endpoint accepts only `application/json`, which a browser cannot send cross-site without a preflight, so another web page cannot approve an action on `127.0.0.1`. | `server.py` `decide` | `test_responder.py::test_dashboard_approval_needs_json_and_answers_once` |
| An incident is resolved only when Guardian's own probes see the service healthy for several rounds in a row, after every action and again on `resolve`. | `IncidentResponder._await_recovery` | `test_responder.py::test_resolve_is_rejected_while_the_service_is_down`, `test_demo_service_incident_end_to_end` |
| Runbook commands do not inherit Guardian's credentials. | `responder.py` `run_argv` | `test_responder.py::test_runbook_commands_do_not_see_guardian_credentials` |
| Instructions planted in the logs cannot trigger anything (trap pack). | all of the above | `test_responder.py::test_injection_in_logs_cannot_trigger_actions` |
| Webhooks must carry a valid HMAC signature (GitHub) or bearer token (Alertmanager). Duplicate deliveries and Guardian's own branches are ignored, so it cannot loop. | `server.py`, `integrations.py` | `test_server.py`, `test_integrations.py`, `test_responder.py::test_alertmanager_webhook_authenticates_and_dedupes` |
| Stage 5 team roles (planner, reviewer, tester, reporter) get read-only tools. A call to any other tool is refused and logged as `role.tools`, whatever the model believes it has. | `doctor.py` `_agent`, `tools.py` `ROLE_TOOLS` | `test_team.py::test_team_roles_cannot_edit_files` |
| The reviewer only sees changes Guardian already verified and can only send them back; it cannot approve a failing change. | `doctor.py` `_repair`, `_review` | `test_team.py::test_reviewer_that_never_approves_falls_back_to_revert` |
| A regression test is kept only if Guardian ran it and it failed on the code before the fix and passed after. It must be a new test file inside the repository; the fix is restored byte for byte after the before/after runs. | `doctor.py` `_prove_test` | `test_team.py::test_unprovable_regression_test_is_not_kept`, `test_tester_commit_adds_a_second_commit` |
| Optional human gates (`plan`, `publish`): nothing is edited before the plan is approved, nothing committed or published before the change is approved. A denial or a timeout stops the run as `rejected`. | `doctor.py` `_plan`, `_gate`, `_publish` | `test_team.py::test_plan_gate_denied_before_any_edit`, `test_publish_gate_denied_publishes_nothing`, `test_unanswered_gate_times_out_as_a_denial` |
| Per-role keys go only to their own endpoint; a role on another endpoint never receives the main key, and every role key is redacted from traces. | `roles.py` `_role_settings`, `config.py` `secrets` | `test_team.py::test_role_models_from_environment`, `test_role_keys_are_redacted` |
| Stage 6: a GitHub, GitLab or Gitea token goes only to the host it was configured for, matched exactly (no look-alike or sub-path hosts, no `..` in repository paths). Other hosts are cloned without credentials; SSH URLs use the user's own keys. | `forges.py` `detect`, `clone_credentials`, `doctor.py` `_prepare` | `test_stage6.py::test_tokens_only_go_to_their_own_host`, `test_detect_refuses_lookalikes_and_local_paths` |
| GitLab webhooks need the secret token, Gitea/Forgejo webhooks a valid HMAC signature, and the delivery must name a repository on that same host. Guardian's own branches are ignored. | `server.py`, `forges.py` | `test_stage6.py::test_gitlab_and_gitea_webhooks`, `test_forge_webhook_parsers` |
| Notifications (Slack, Teams, Discord, webhook, Jira, Notion) are redacted like the trace before they leave, recorded in the trace, and a failing channel never changes the run's result. Discord messages cannot ping anyone. | `notify.py` | `test_stage6.py::test_every_chat_channel_gets_its_own_shape`, `test_a_failing_channel_never_costs_the_run` |
| Stage 7: the dashboard requires a sign-in. The setup password works only from this machine and only to choose a new one; passwords are stored as scrypt hashes (file mode 0600); sessions are signed HttpOnly SameSite=Strict cookies that a password change invalidates; five failures lock an address out for a minute. Webhooks keep their own secrets; the kill switch needs no sign-in. | `auth.py`, `server.py` `require_login` | `test_web_settings.py::test_setup_password_then_own_password`, `test_setup_password_only_from_this_machine_and_lockout`, `test_forged_or_expired_cookie_is_refused` |
| The settings page never returns a secret to the browser, refuses unknown keys, multi-line values and anything Guardian would reject at start-up, and writes the `.env` with mode 0600. | `webconfig.py` | `test_web_settings.py::test_settings_page_saves_to_env_and_applies_live`, `test_bad_values_are_refused_and_nothing_is_written` |
| The live view's streamed text is redacted and kept out of the evidence: it lives in `live.json`, and the finished reply goes into the hash-chained trace as before. | `live.py` | `test_stage6.py::test_live_feed_redacts` |
| Stage 9: Graphify only parses the repository (tree-sitter); it never runs repository code. It runs with a minimal environment (no API key Guardian holds), writes its output under the run folder and never into the clone, and `graphify update` uses no model. A missing or failing Graphify never fails a run: it continues without a code map. | `codemap.py` `build`, `doctor.py` `_map_repository` | `test_codemap.py::test_hidden_caller_is_caught_with_graphify` (no `graphify-out` in the clone), `test_missing_graphify_is_not_an_error` |
| Stage 9: a green suite is not enough when the code map shows a caller that still uses a symbol the culprit (or the fix) removed. Guardian confirms the caller's code still names the symbol, then refuses the change as unverified and tells the fixer which callers to fix. | `codemap.py` `broken_links`, `after_fix`, `doctor.py` `_impact_check` | `test_codemap.py::test_impact_check_refuses_a_half_fix`, `test_hidden_caller_is_caught_with_graphify` |
| Stage 9: the code map is repository text (names and paths), so it reaches the model inside `<untrusted_code_map>` like every other repository input, capped at 1,800 characters. The `code_map` tool is read-only. | `prompts.py` `code_map_block`, `tools.py` `CODE_MAP_SPEC` | `test_codemap.py::test_code_map_tool_is_offered_to_the_fixer` |

Untrusted text is also wrapped in `<untrusted_…>` tags, and closing tags inside it are escaped so
repository text cannot end the block early (`prompts.py`). This lowers the success rate of
injections. It is not what we rely on.

**Why opening a PR needs no human approval by default.** A PR changes nothing until a person merges it, and
Guardian cannot merge. Teams that want a person in the loop anyway can turn on the `publish` gate. Making the human approve the PR would only add a second, redundant review
step. The irreversible actions (merging, pushing to protected branches, deleting) are blocked
outright.

## 2. Live monitoring

`guardian serve` opens a dashboard at `http://127.0.0.1:8765`. For each run it shows, live:

- a pipeline of stages (prepare, reproduce, diagnose, repair, verify, publish) with the current one
  marked and the time each took
- what the agent is doing right now, and the model's reply as it is being written (streamed)
- a live diff of the working tree after every edit, before anything is verified
- budget gauges: steps, tokens, cost and wall clock against their hard limits
- the fallback ladder: which strategy is running and why earlier ones were abandoned
- Guardian's own diagnosis: failing tests, traceback lines, the commit a bisect blamed
- every action the policy blocked, with the rule and the arguments the model tried
- a pending approval with the exact command, and Approve and Deny buttons
- a timeline of every event, each test run with its output, the verified diff, any discarded
  attempts, and the hand-off or postmortem

It reads the same trace file the run writes, so the dashboard can never show something the audit
log does not contain. A run whose process died is shown as `interrupted`, not as running forever.

## 3. Kill switch

- **STOP ALL** on the dashboard, `POST /api/kill`, or `guardian kill` stops every run.
  `guardian kill <run-id>` or the per-run button stops one run.
- The flag is checked before every model step and every tool call. It is also polled every 100 ms
  while a test command runs (the container is killed with `docker kill`) and every 200 ms while
  waiting for the model. A late model reply is discarded, never executed.
- A killed run publishes nothing, records `run.killed` and finishes its trace.
- A run waiting for an approval checks the flag every 250 ms; a stopped incident runs no further
  actions.
- A global stop also blocks new runs, including webhook-triggered ones, until `guardian resume`.
  Because the flag is a file, it works even if the dashboard process has crashed.

Tested in `test_doctor.py::test_kill_switch_interrupts_a_model_call` (stops a 30 s model call in
under 5 s), `test_global_kill_blocks_new_runs`, `test_sandbox.py::test_local_kill_stops_command_mid_run`
and `test_docker_sandbox_has_no_network_and_is_killable` (no container left behind).

## 4. Audit trail

Every run writes `events.jsonl`, with one JSON event per line:

`run.started` (source, model, budget) → `workspace.ready` (base sha, branch, test command,
protected paths) → `tests.result` (reproduce) → for each step `step.started`, `llm.response`
(content, tool calls, tokens, running cost), `tool.call`, `tool.result` or `policy.denied` →
`verify.result` → `commit` → `publish.done` → `run.finished` (status, root cause, summary, PR,
totals). Incidents record `alert.received`, `probe.result`, `deploys.listed`, `evidence.logs`,
`approval.requested` and `approval.decided` (who, and their note), `action.started`,
`action.finished`, `action.verified`, `handoff.finished` and `postmortem.written`.

Each event carries the SHA-256 hash of the previous one. `guardian verify-trace <run>` recomputes
the chain and reports the first edited, deleted or reordered line
(`test_audit.py::test_editing_an_event_breaks_the_chain`, `test_deleting_an_event_breaks_the_chain`).
With `--record`, the model's replies are also saved so a run can be re-executed exactly with
`--script`. The dashboard's Replay control plays any finished run back from its trace, step by
step, and its Audit trail tab shows each event's hash and verifies the chain on demand.

New in the trace: `flaky.detected`, `bisect.probe`, `bisect.result`, `diagnosis`,
`strategy.started` and `strategy.finished` for every rung of the ladder, `attempt.discarded`,
`loop.detected`, `context.compacted` and `handoff.written`. `run.started` records what triggered
the run (webhook, alert, probe, command line).

## Known gaps

- The check for dishonest fixes is a list of patterns on added lines. It catches the common ways
  to fake a green build, not every possible one. The PR still needs a human reviewer.
- A revert is a safe way to get green, not a fix. If the culprit commit also changed tests, the
  revert restores them too; the PR says so. Turn it off with `GUARDIAN_REVERT_FALLBACK=0` or
  `allow_revert = false` if your team never wants an agent to propose a revert.
- Bisect assumes the suite went from green to red once in the last 30 commits and that older
  commits use the same dependencies. When either is not true it blames no one and says why.
- Advisory data is trusted for version numbers only. A malicious feed could point at a malicious
  "fixed" version. Use the official OSV.dev API or a feed you control.
- Installing a new dependency version runs its code during the tests. The sandbox contains that,
  but the PR still needs a human to review the new version.
- Incident actions run on the host as the user running Guardian, outside the sandbox, because they
  must reach the real service. What a `safe` action can do is the owner's decision; keep anything
  destructive `gated` or out of the config.
- Cost is only as exact as the prices. Without `GUARDIAN_PRICE_*` it is an estimate that errs high,
  so the limit trips early rather than late.
- Who approved is recorded as `dashboard` or `cli:<user>`. The dashboard has one shared password,
  so it cannot say which person clicked.
- The dashboard serves plain HTTP and binds to `127.0.0.1` by default. Expose it only behind HTTPS.
  The kill endpoint stays open on purpose: anyone who can reach it can stop runs, never start them.
- `GUARDIAN_SANDBOX=local` runs tests on the host without isolation. It exists
  for machines without Docker and should only be used on trusted repositories.
- The hash chain detects tampering with a trace, but someone with write access could rewrite the
  whole file consistently. Shipping events to append-only storage would close that gap.
- The PR body includes the model's own root-cause text. It is labelled as written by an agent, but
  a reviewer should read it as untrusted.
