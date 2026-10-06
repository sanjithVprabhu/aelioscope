// node:test reporter: maps AC IDs in test names (AC-XXX-01, AC-XXX-05/06, AC-XXX-01..04) to outcomes and writes
// artifacts/acceptance/node-test.json in the same shape as the pytest plugin.
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../../../', import.meta.url));
const OUT = process.env.AELIO_AC_RESULTS_NODE || `${ROOT}artifacts/acceptance/node-test.json`;

export function acIds(name) {
  const ids = [];
  for (const m of name.matchAll(/AC-([A-Z]+)-(\d{2})((?:(?:\/|\.\.)\d{2})*)/g)) {
    const [, area, first, rest] = m;
    const nums = [Number(first)];
    for (const [, sep, n] of rest.matchAll(/(\/|\.\.)(\d{2})/g)) {
      if (sep === '/') nums.push(Number(n));
      else for (let i = nums[nums.length - 1] + 1; i <= Number(n); i++) nums.push(i);
    }
    for (const n of nums) ids.push(`AC-${area}-${String(n).padStart(2, '0')}`);
  }
  return [...new Set(ids)];
}

export default async function* acReporter(source) {
  const results = {};
  for await (const event of source) {
    if (event.type !== 'test:pass' && event.type !== 'test:fail') continue;
    const d = event.data;
    if (d.details?.type === 'suite') continue;
    const outcome = event.type === 'test:fail' ? 'failed' : d.skip || d.todo ? 'skipped' : 'passed';
    const node = `${d.file ? relative(ROOT, d.file) : '?'}::${d.name}`;
    for (const ac of acIds(d.name)) {
      const bucket = (results[ac] ??= { passed: [], failed: [], skipped: [] });
      bucket[outcome].push(node);
    }
  }
  mkdirSync(dirname(OUT), { recursive: true });
  const sorted = Object.fromEntries(Object.keys(results).sort().map((k) => [k, results[k]]));
  writeFileSync(OUT, JSON.stringify(sorted, null, 1));
  yield `acceptance results: ${Object.keys(sorted).length} AC IDs -> ${relative(ROOT, OUT)}\n`;
}
