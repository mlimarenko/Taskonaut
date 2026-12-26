import path from 'node:path';
import { serverRoot } from './bundled-notices.mjs';

/** Keep production and watch builds on the same emitted-license inventory. */
export async function buildNative({ watch = false } = {}) {
  const { build } = await import('vite');
  const configFile = path.join(serverRoot, 'native/web/vite.config.ts');
  return build({
    configFile,
    build: {
      watch: watch ? {} : undefined,
    },
  });
}

if (import.meta.main) {
  await buildNative({ watch: process.argv.includes('--watch') });
}
