#!/usr/bin/env bash
# V1 demo (Git Bash): one prompt -> a scripted AI company builds a CLI todo app,
# the independent tester runs the real tests, then the full event log is printed.
#
# Offline: uses the scripted demo LLM (--fake), so no API key is needed.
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

GOAL="Build a CLI todo app in Python with add, list, done"
OUT="$AICORP_HOME/run-output.txt"

set +e
uv run aicorp run "$GOAL" --yes --fake | tee "$OUT"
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
