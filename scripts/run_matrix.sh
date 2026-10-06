#!/usr/bin/env bash
# Full local scenario matrix: every documented runner command plus the wider scenario/API/stream matrix,
# strict verification and cross-language parity for each artifact set. Exit non-zero on any failure.
set -uo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-.venv/bin/python}
OUT=${OUT:-artifacts}
ALL=python,node
APIS=chat,responses,anthropic
fail=0
results=()

run() {
  local name=$1; shift
  echo "### $name: $*"
  "$PY" -m aelio_sandbox.run "$@" --output "$OUT/$name"
  local rc=$?
  if [[ $rc -eq 0 && $name != handoff ]]; then
    "$PY" -m aelio_sandbox.verify "$OUT/$name" --strict >/dev/null || rc=1
    if [[ " $* " == *" --languages $ALL "* ]]; then
      "$PY" scripts/compare_parity.py "$OUT/$name" >/dev/null || rc=1
    fi
  fi
  results+=("$name=$rc")
  [[ $rc -ne 0 ]] && fail=1
}

# Documented commands (07-sandbox-runbook.md)
run weather --languages $ALL --apis $APIS --scenario weather-two-cities
run stream --languages $ALL --apis chat --scenario stream-finish-then-usage --stream
run retry --languages $ALL --apis chat --scenario retry-429 --provider-max-retries 1
run recovery --languages $ALL --apis chat --scenario weather-two-cities --collector-fault logs-503-once
run hashes-only --languages $ALL --apis chat --scenario weather-two-cities --capture-content false
run outage --languages $ALL --apis chat --scenario weather-two-cities --collector-fault unavailable --expect-export-failure
# Wider matrix
run weather-stream --languages $ALL --apis $APIS --scenario weather-two-cities --stream
run stream-tools --languages $ALL --apis $APIS --scenario stream-tools --stream
run stream-no-usage --languages $ALL --apis $APIS --scenario stream-no-usage --stream
run finish-then-usage --languages $ALL --apis $APIS --scenario stream-finish-then-usage --stream
run gzip --languages $ALL --apis $APIS --scenario gzip
run pii --languages $ALL --apis $APIS --scenario pii
run slow --languages $ALL --apis $APIS --scenario slow --stream
run echo --languages $ALL --apis $APIS --scenario echo
run http-400 --languages $ALL --apis $APIS --scenario http-400
run retry-all --languages $ALL --apis $APIS --scenario retry-429 --provider-max-retries 1
run unanswered-tool --languages $ALL --apis $APIS --scenario unanswered-tool
run hashes-only-all --languages $ALL --apis $APIS --scenario weather-two-cities --capture-content false
run recovery-traces --languages $ALL --apis chat --scenario weather-two-cities --collector-fault traces-503-once
run recovery-429 --languages $ALL --apis chat --scenario weather-two-cities --collector-fault logs-429-retry-after
run python-async --languages python --apis $APIS --scenario weather-two-cities --async
run handoff --handoff

echo
printf '%s\n' "${results[@]}"
exit $fail
