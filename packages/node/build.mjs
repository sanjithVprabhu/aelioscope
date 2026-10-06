// Build ESM + CJS entry points, the worker bundle, an internal test bundle, and declarations.
import { build } from 'esbuild';
import { execFileSync } from 'node:child_process';
import { rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const dist = join(here, 'dist');
rmSync(dist, { recursive: true, force: true });

const common = { bundle: true, platform: 'node', target: 'node22', sourcemap: false, logLevel: 'warning', logOverride: { 'empty-import-meta': 'silent' } };

await Promise.all([
  build({ ...common, entryPoints: [join(here, 'src/index.ts')], format: 'esm', outfile: join(dist, 'index.mjs') }),
  build({ ...common, entryPoints: [join(here, 'src/index.ts')], format: 'cjs', outfile: join(dist, 'index.cjs') }),
  build({ ...common, entryPoints: [join(here, 'src/worker.ts')], format: 'cjs', outfile: join(dist, 'worker.cjs') }),
  build({ ...common, entryPoints: [join(here, 'src/internal.ts')], format: 'esm', outfile: join(dist, 'internal.mjs') }),
]);

const tsc = join(here, '..', '..', 'node_modules', '.bin', 'tsc');
execFileSync(tsc, ['-p', join(here, 'tsconfig.json'), '--emitDeclarationOnly'], { stdio: 'inherit' });
console.log('built', dist);
