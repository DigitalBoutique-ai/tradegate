#!/usr/bin/env bash
# Runs the six acceptance gates from BUILD_PROMPT.md. Any failure exits non-zero.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-.venv/bin/python}
BIN=$(dirname "$PY")/tradegate

echo "== Gate 1: pytest green + core coverage >= 95%"
"$PY" -m pytest -q --cov=tradegate.core --cov-fail-under=95 --cov-report=term | tail -3

echo "== Gate 2: no float( in tradegate/core/"
if grep -rn "float(" tradegate/core/; then echo "FAIL"; exit 1; else echo "ok (no matches)"; fi

echo "== Gate 3: core imports stdlib only"
"$PY" -m pytest -q tests/test_gates.py::test_gate3_core_imports_only_stdlib_or_core | tail -1

echo "== Gate 4: adversarial suite"
"$PY" -m pytest -q tests/test_adversarial.py | tail -1

echo "== Gate 5: audit verify detects a hand-edited record (real CLI)"
TMP=$(mktemp -d)
NOW=$("$PY" -c "from datetime import datetime,timezone;print(datetime.now(timezone.utc).isoformat())")
TODAY=${NOW%%T*}
cat > "$TMP/orders.json" <<JSON
[{"id":"g5","venue":"hyperliquid","symbol":"BTC-PERP","side":"buy","order_type":"limit","quantity":"0.01",
  "notional":"600","limit_price":"60000","time_in_force":"gtc","strategy_id":"gate5","proposed_at":"$NOW"}]
JSON
echo "{\"equity\":\"10000\",\"free_collateral\":\"10000\",\"daily\":{\"date\":\"$TODAY\"}}" > "$TMP/ctx.json"
"$BIN" check --orders "$TMP/orders.json" --limits examples/perps_lab/limits.json --context "$TMP/ctx.json" \
  --state-dir "$TMP/st" > /dev/null
"$BIN" audit verify --state-dir "$TMP/st" > /dev/null && echo "clean log verifies"
sed -i.bak '1s/"quantity":"0.01"/"quantity":"9.99"/' "$TMP/st/audit.jsonl"
set +e; OUT=$("$BIN" audit verify --state-dir "$TMP/st"); CODE=$?; set -e
echo "$OUT" | tr -d '\n' | sed 's/  */ /g'; echo
[ "$CODE" -eq 5 ] && echo "ok (exit 5, break reported)" || { echo "FAIL (exit $CODE)"; exit 1; }
rm -rf "$TMP"

echo "== Gate 6: README first paragraph"
"$PY" -m pytest -q tests/test_gates.py::test_gate6_readme_first_paragraph | tail -1
sed -n '3p' README.md

echo "ALL GATES PASSED"
