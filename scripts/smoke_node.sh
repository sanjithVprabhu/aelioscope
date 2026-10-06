#!/usr/bin/env bash
# Quick manual smoke: start collector + mock on random ports, run the built Node agent per API, print summaries.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-.venv/bin/python}
SCENARIO=${SCENARIO:-weather-two-cities}
APIS=${APIS:-chat responses anthropic}
tmp=$(mktemp -d)
"$PY" -m aelio_sandbox.collector --host 127.0.0.1 --port 0 >"$tmp/col.json" &
CP=$!
"$PY" -m aelio_sandbox.mock_provider --host 127.0.0.1 --port 0 --scenario "$SCENARIO" >"$tmp/mock.json" &
MP=$!
trap 'kill $CP $MP 2>/dev/null || true; rm -rf "$tmp"' EXIT
for _ in $(seq 50); do [[ -s "$tmp/col.json" && -s "$tmp/mock.json" ]] && break; sleep 0.1; done
get() { "$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$1" "$2"; }
COL=$(get "$tmp/col.json" url)
MB=$(get "$tmp/mock.json" base_url)
MA=$(get "$tmp/mock.json" authority)
for api in $APIS; do
  curl -s -XPOST "$COL/debug/reset" -d '{}' >/dev/null
  AELIO_ENDPOINT=$COL MOCK_BASE_URL=$MB MOCK_AUTHORITY=$MA AGENT_API=$api AGENT_SCENARIO=$SCENARIO timeout 30 node sandbox/agents/dist/node-agent.mjs || echo "agent exit=$?"
  curl -s "$COL/debug/summary" | "$PY" -c "import json,sys;s=json.load(sys.stdin);print('$api', {k:s[k] for k in ['unique_llm_spans','unique_tool_spans','unique_cases','unique_message_records','unique_tool_def_records','validation_errors','missing_content','hash_conflicts','link_errors']})"
done
