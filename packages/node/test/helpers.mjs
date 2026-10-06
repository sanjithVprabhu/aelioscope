// Shared test helpers: fixture paths, Python reference runner, loopback sandbox services (collector + mock).
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

export const ROOT = fileURLToPath(new URL('../../../', import.meta.url));
export const FIX = new URL('../../../contracts/fixtures/', import.meta.url);
export const PY = process.env.AELIO_PYTHON || (existsSync(`${ROOT}.venv/bin/python`) ? `${ROOT}.venv/bin/python` : 'python3');
export const PROVIDER_KEY = 'sandbox-provider-key';
export const AELIO_KEY = 'sandbox-aelio-key';

/** Run scripts/py_golden.py with a corpus and return the Python SDK's reference outputs. */
export function pythonGolden(corpus) {
  const r = spawnSync(PY, [`${ROOT}scripts/py_golden.py`], { input: JSON.stringify(corpus), encoding: 'utf8', maxBuffer: 64 << 20 });
  if (r.status !== 0) throw new Error(`py_golden failed: ${r.stderr}`);
  return JSON.parse(r.stdout);
}

function startService(args) {
  return new Promise((resolve, reject) => {
    const proc = spawn(PY, args, { cwd: ROOT, stdio: ['ignore', 'pipe', 'inherit'] });
    const rl = createInterface({ input: proc.stdout });
    const timer = setTimeout(() => reject(new Error(`timeout starting ${args.join(' ')}`)), 15000);
    rl.once('line', (line) => {
      clearTimeout(timer);
      resolve({ proc, info: JSON.parse(line) });
    });
    proc.once('exit', (code) => reject(new Error(`${args.join(' ')} exited ${code}`)));
  });
}

async function http(method, url, body) {
  const r = await fetch(url, { method, headers: { 'content-type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await r.text();
  return text ? JSON.parse(text) : null;
}

export class Collector {
  constructor(url) {
    this.url = url;
  }
  reset() {
    return http('POST', `${this.url}/debug/reset`, {});
  }
  faults(...faults) {
    return http('POST', `${this.url}/debug/faults`, { faults });
  }
  summary() {
    return http('GET', `${this.url}/debug/summary`);
  }
  async spans() {
    return (await http('GET', `${this.url}/debug/records?kind=spans&limit=100000`)).items;
  }
  async contents() {
    return (await http('GET', `${this.url}/debug/records?kind=contents&limit=100000`)).items;
  }
  async llm() {
    return (await this.spans()).filter((s) => s.attributes['aelio.span.kind'] === 'llm').sort((a, b) => (BigInt(a.start_ns) < BigInt(b.start_ns) ? -1 : 1));
  }
  async tools() {
    return (await this.spans()).filter((s) => s.attributes['aelio.span.kind'] === 'tool');
  }
  async message(hash) {
    const c = (await this.contents()).find((x) => x.hash === hash);
    return c ? JSON.parse(c.body) : null;
  }
  async assertClean(timeoutMs = 5000) {
    const deadline = Date.now() + timeoutMs;
    let s;
    for (;;) {
      s = await this.summary();
      if ((!s.missing_content.length && !s.link_errors.length) || Date.now() > deadline) break;
      await new Promise((r) => setTimeout(r, 50));
    }
    const problems = Object.fromEntries(['validation_errors', 'hash_conflicts', 'span_conflicts', 'missing_content', 'link_errors'].filter((k) => s[k].length).map((k) => [k, s[k]]));
    if (Object.keys(problems).length) throw new Error(`collector not clean: ${JSON.stringify(problems).slice(0, 4000)}`);
    return s;
  }
}

export class Mock {
  constructor(info) {
    this.baseUrl = info.base_url;
    this.authority = info.authority;
    this.root = info.base_url.replace(/\/v1$/, '');
  }
  scenario(name, options = {}) {
    return http('POST', `${this.root}/debug/scenario`, { scenario: name, options });
  }
  async requests() {
    return (await http('GET', `${this.root}/debug/requests`)).requests;
  }
}

/** Start one collector + one mock provider for a test file; returns handles and a stop() function. */
export async function startSandbox() {
  const [c, m] = await Promise.all([
    startService(['-m', 'aelio_sandbox.collector', '--host', '127.0.0.1', '--port', '0']),
    startService(['-m', 'aelio_sandbox.mock_provider', '--host', '127.0.0.1', '--port', '0']),
  ]);
  return {
    collector: new Collector(c.info.url),
    mock: new Mock(m.info),
    stop() {
      c.proc.kill();
      m.proc.kill();
    },
  };
}
