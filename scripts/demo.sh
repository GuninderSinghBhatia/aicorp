#!/usr/bin/env bash
# Demos (Git Bash). Offline: they use a scripted demo LLM (--fake), so no API key is needed.
#
#   scripts/demo.sh        V1: one prompt -> a scripted AI company builds a CLI todo app,
#                          the independent tester runs the real tests.
#   scripts/demo.sh v2     V2 in ONE run, with a company cap of $0.50 (--budget 0.5):
#                          the builder sends the planner a spec_gap, the planner answers in
#                          the thread, the builder hires intern1, spend passes 80% of the
#                          cap, HR turns the hiring freeze on, the builder's second hire
#                          (intern2) is denied with hiring_freeze, the tester passes.
#                          Same as:
#     uv run aicorp run "Build a URL shortener API with tests" --fake --demo shortener --yes --budget 0.5
#                          (0.5 = FREEZE_DEMO_BUDGET_USD in src/aicorp/demo/v2_script.py;
#                          with a cap of about $0.55 or more there is no freeze and intern2
#                          is hired instead.)
# Both print the full event log at the end; for V2 also try `uv run aicorp org <run_id>`.
#
# Real model instead of --fake:
#   export AICORP_MODEL_STRONG="anthropic:claude-sonnet-5-5"   # CEO and tester
#   export AICORP_MODEL_CHEAP="anthropic:claude-haiku-5-5"     # planner, builder, fixer
#   export ANTHROPIC_API_KEY=...        # the provider's own key variable (never logged)
#   export AICORP_BUDGET_USD=2          # optional company cap in USD
#   uv run aicorp run "Build a CLI todo app in Python with add, list, done"
# Other providers work the same way ("openai:<model>" + OPENAI_API_KEY, etc.); set
# AICORP_PRICES for models not in the built-in price table.
#
# Stop a live run from another terminal:  uv run aicorp kill <run_id>
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

export AICORP_HOME="$REPO/.aicorp-demo"
rm -rf "$AICORP_HOME"
mkdir -p "$AICORP_HOME"
echo '*' > "$AICORP_HOME/.gitignore"   # keep demo data out of git

OUT="$AICORP_HOME/run-output.txt"

set +e
if [ "${1:-v1}" = "v2" ]; then
  GOAL="Build a URL shortener API with tests"
  uv run aicorp run "$GOAL" --yes --fake --demo shortener --budget 0.5 | tee "$OUT"
else
  GOAL="Build a CLI todo app in Python with add, list, done"
  uv run aicorp run "$GOAL" --yes --fake | tee "$OUT"
fi
STATUS=${PIPESTATUS[0]}
set -e

RUN_ID="$(sed -n 's/^run_id: //p' "$OUT" | head -n1 | tr -d '\r')"
if [ -z "$RUN_ID" ]; then
  echo "demo: could not find the run id in the output" >&2
  exit 1
fi

echo
echo "=== Event log for $RUN_ID ==="
uv run aicorp events "$RUN_ID"

echo
echo "demo: run exited with code $STATUS (0 = finished with passing tests)"
echo "demo: data under $AICORP_HOME"
exit "$STATUS"
