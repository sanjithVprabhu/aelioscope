// Compile the Node dummy agent to plain JS so the sandbox runs it without a TypeScript loader.
import { build } from 'esbuild';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
await build({
  entryPoints: [join(here, 'node-agent.ts')],
  outfile: join(here, 'dist', 'node-agent.mjs'),
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node22',
  packages: 'external',
  logLevel: 'warning',
});
console.log('built', join(here, 'dist', 'node-agent.mjs'));
