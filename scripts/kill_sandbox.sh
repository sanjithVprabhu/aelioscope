#!/usr/bin/env bash
# Stop stray sandbox services and test runners left behind by interrupted local runs.
for pat in "python -m aelio_sandbox" "node --test" "test/integration-" "node-agent.mjs"; do
  pgrep -f -- "$pat" | while read -r pid; do
    [[ "$pid" != "$$" ]] && kill "$pid" 2>/dev/null
  done
done
exit 0
