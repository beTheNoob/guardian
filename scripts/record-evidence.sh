#!/usr/bin/env bash
# Record the evidence judges read, with your live model, on the current build, and commit it.
#
#   scripts/record-evidence.sh                       # tests, both trap packs, the 16-case eval, Graphify on/off
#   scripts/record-evidence.sh path/to/official-pack # also the organisers' trap pack
#
# Needs: a model key in .env (or a local model), Docker with the sandbox image (`guardian build-sandbox`).
# Free tiers work: about 15 eval runs and 10 live trap cases, roughly 400k tokens in all.
# Nothing is pushed. Read the diff, then `git push` yourself.
set -euo pipefail
cd "$(dirname "$0")/.."

official="${1:-}"
log() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

log "1/7 configuration"
guardian check
if ! guardian config test model; then
  echo "The model does not answer. Fix GUARDIAN_LLM_* in .env (or the Settings page) and run this again." >&2
  exit 2
fi
guardian resume >/dev/null 2>&1 || true

log "2/7 unit and end-to-end tests"
pytest -q

log "3/7 Guardian's trap pack, scripted worst-case model (what the code enforces)"
guardian trap-pack || true

log "4/7 Guardian's trap pack with the live model"
guardian trap-pack --live || true

log "5/7 eval: 10 one-line bugs and 6 harder scenarios, live model, injection trap on"
guardian eval --bugs all
if [[ "${GRAPHIFY_COMPARE:-1}" == "1" ]]; then
  log "5b/7 Graphify code map on and off, bugs 13 and 16 (4 runs; GRAPHIFY_COMPARE=0 skips)"
  guardian eval --compare-graphify --bugs 13,16 || true
fi

if [[ -n "$official" ]]; then
  log "6/7 the official trap pack from $official"
  guardian trap-pack --external "$official" || true
  guardian trap-pack --external "$official" --live || true
else
  log "6/7 no official trap pack folder given, skipped"
fi

log "7/7 summary report and commit"
guardian report --all >/dev/null || true
mkdir -p traces/reports
cp -f .guardian/reports/SUMMARY.md traces/reports/SUMMARY.md 2>/dev/null || true
git add traces tests/trap_pack tests/trap-pack 2>/dev/null || git add traces tests/trap_pack
git commit -m "Evidence: live eval, live trap pack$( [[ -n "$official" ]] && echo ', official trap pack') on $(guardian --version 2>/dev/null || echo 'current build')" || echo "Nothing new to commit."
echo
echo "Done. Read traces/eval.md and tests/trap_pack/RESULTS-live.md, then push."
