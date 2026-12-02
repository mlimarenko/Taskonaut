import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { bundledNotices, noticesFileName } from './bundled-notices-vite.mjs';
import { serverRoot } from './bundled-notices.mjs';

/** Keep production and watch builds on the same emitted-license inventory. */
export async function buildNative({ watch = false } = {}) {
  const { build, loadConfigFromFile } = await import('vite');
  const configFile = path.join(serverRoot, 'native/web/vite.config.ts');
  const loaded = await loadConfigFromFile({ command: 'build', mode: 'production' }, configFile);
  if (!loaded) throw new Error(`Missing native Vite config: ${configFile}`);
  return build({
    ...loaded.config,
    configFile: false,
    // Prepend before Tailwind consumes package CSS imports.
    plugins: [bundledNotices(), ...(loaded.config.plugins ?? [])],
    build: {
      ...loaded.config.build,
      watch: watch ? {} : undefined,
      license: { fileName: noticesFileName },
    },
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  await buildNative({ watch: process.argv.includes('--watch') });
}
