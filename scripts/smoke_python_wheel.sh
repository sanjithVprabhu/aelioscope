#!/usr/bin/env bash
# Build the aelio wheel + sdist, install the wheel into a clean venv (no repo on sys.path), and run a real
# OpenAI-client call against the loopback mock with export to the loopback collector.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PY:-.venv/bin/python}
[[ $PY == /* ]] || PY="$PWD/$PY"
export PIP_DISABLE_PIP_VERSION_CHECK=1
work=$(mktemp -d)
trap 'kill ${CP:-} ${MP:-} 2>/dev/null || true; rm -rf "$work"' EXIT

"$PY" -m build --no-isolation --outdir "$work/dist" packages/python >"$work/build.log" 2>&1 || { cat "$work/build.log"; exit 1; }
wheel=$(ls "$work"/dist/aelio-*.whl)
sdist=$(ls "$work"/dist/aelio-*.tar.gz)
echo "built $(basename "$wheel") $(basename "$sdist")"
wheel_files=$("$PY" -c "import sys,zipfile;print('\n'.join(zipfile.ZipFile(sys.argv[1]).namelist()))" "$wheel")
sdist_files=$(tar -tzf "$sdist")
for f in aelio/_contract/fields.json aelio/_contract/default-v1.json aelio/py.typed; do
  [[ $wheel_files == *"$f"* ]] || { echo "wheel missing $f"; exit 1; }
  [[ $sdist_files == *"src/$f"* ]] || { echo "sdist missing $f"; exit 1; }
done

"$PY" -m venv "$work/venv"
V="$work/venv/bin/python"
# Runtime deps are installed at the pinned lock versions (package installation may use the network; the test does not).
"$V" -m pip install -q --no-deps "$wheel"
"$V" -m pip install -q $(grep -E '^(opentelemetry-proto|protobuf|openai|requests)==' requirements-dev.lock)

"$PY" -m aelio_sandbox.collector --host 127.0.0.1 --port 0 >"$work/col.json" &
CP=$!
"$PY" -m aelio_sandbox.mock_provider --host 127.0.0.1 --port 0 --scenario echo >"$work/mock.json" &
MP=$!
for _ in $(seq 100); do [[ -s "$work/col.json" && -s "$work/mock.json" ]] && break; sleep 0.1; done

ROOT=$PWD
mkdir -p "$ROOT/artifacts/python"
cd "$work"
COL=$("$PY" -c "import json;print(json.load(open('col.json'))['url'])") \
MOCK=$("$PY" -c "import json;print(json.load(open('mock.json'))['base_url'])") \
AUTH=$("$PY" -c "import json;print(json.load(open('mock.json'))['authority'])") \
"$V" - <<'EOF' | tee "$ROOT/artifacts/python/wheel-smoke.json"
import asyncio, json, os, sys, urllib.request
import aelio, openai, requests
assert "Aelioscope/packages" not in aelio.__file__, aelio.__file__
aelio.init(api_key="sandbox-aelio-key", endpoint=os.environ["COL"], service_name="wheel-smoke", compatible_hosts=[os.environ["AUTH"]])
assert aelio.instrument_requests() is True
with openai.OpenAI(api_key="sandbox-provider-key", base_url=os.environ["MOCK"], max_retries=0) as c:
    out = c.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "wheel"}]).choices[0].message.content


async def async_call() -> str:
    async with openai.AsyncOpenAI(api_key="sandbox-provider-key", base_url=os.environ["MOCK"], max_retries=0) as ac:
        r = await ac.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "async"}])
        return r.choices[0].message.content


aout = asyncio.run(async_call())
with requests.Session() as s:
    s.trust_env = False
    rq = s.post(os.environ["MOCK"] + "/chat/completions", headers={"Authorization": "Bearer sandbox-provider-key"}, json={"model": "mock-weather", "messages": [{"role": "user", "content": "requests"}]}).json()
r = aelio.flush(5.0)
aelio.shutdown(5.0)
s = json.load(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(os.environ["COL"] + "/debug/summary"))
ok = out == "Echo: wheel" and aout == "Echo: async" and rq["choices"][0]["message"]["content"] == "Echo: requests" and r.completed and s["unique_llm_spans"] == 3 and not s["validation_errors"] and not s["missing_content"]
print(json.dumps({"installed_from": aelio.__file__, "version": aelio.__version__, "answer": out, "async_answer": aout, "requests_answer": rq["choices"][0]["message"]["content"], "flush_completed": r.completed, "llm_spans": s["unique_llm_spans"], "ok": ok}))
sys.exit(0 if ok else 1)
EOF
