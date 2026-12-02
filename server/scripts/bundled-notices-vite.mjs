import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { generateNotices, noticesFileName, serverRoot } from './bundled-notices.mjs';

// Parse the first CSS import component, not its optional layer/supports/media tail.
// PostCSS parses the surrounding stylesheet; unsupported/dynamic imports fail closed.
export function cssImportSpecifier(params) {
  const value = params.replace(/^(?:\s|\/\*[\s\S]*?\*\/)+/, '');
  const quoted = /^(?:url\(\s*)?(["'])((?:\\(?:\r\n|[\s\S])|[^\\])*?)\1\s*(\))?/i.exec(value);
  let specifier;
  if (quoted) {
    if (/^url\(/i.test(value) && !quoted[3]) throw new Error(`Unresolved CSS import: ${params}`);
    specifier = quoted[2];
  } else {
    const url = /^url\(\s*((?:\\.|[^\s()"'\\])+)\s*\)/i.exec(value);
    if (!url) throw new Error(`Unresolved CSS import: ${params}`);
    specifier = url[1];
  }
  specifier = specifier.replace(/\\(?:([a-f0-9]{1,6})\s?|\r\n|[\n\r\f]|(.))/gi,
    (_, hex, character) => hex ? String.fromCodePoint(parseInt(hex, 16) || 0xfffd) : character ?? '');
  if (!specifier || /^(?:[a-z][a-z\d+.-]*:|\/\/|#)/i.test(specifier)) {
    throw new Error(`Unresolved CSS import: ${params}`);
  }
  return specifier;
}

/** Add BEFORE Tailwind. Vite root may be native/web; inventoryRoot must be server/.
 * Configure build.license.fileName = noticesFileName (JSON, not markdown).
 * The generated asset is emitted into the same output directory as index.html.
 */
export function bundledNotices({ inventoryRoot = serverRoot } = {}) {
  const require = createRequire(path.join(inventoryRoot, 'package.json'));
  let resolveCss;
  let parseCss;
  const css = new Map();
  const renderedCss = new Set();

  async function cssImports(code, id, seen) {
    if (seen.has(id)) return;
    seen.add(id);
    const imports = [];
    parseCss(code, { from: id }).walkAtRules(/^import$/i, (rule) => {
      imports.push(cssImportSpecifier(rule.params));
    });
    for (const specifier of imports) {
      const resolved = await resolveCss(specifier, id);
      if (!resolved) throw new Error(`Unresolved CSS import ${specifier} in ${id}`);
      const file = resolved.split('?')[0];
      await cssImports(readFileSync(file, 'utf8'), file, seen);
    }
  }

  return {
    name: 'harness:bundled-notices',
    apply: 'build',
    enforce: 'pre',
    configResolved(config) {
      if (config.build.license?.fileName !== noticesFileName) {
        throw new Error(`Configure build.license.fileName = ${noticesFileName}`);
      }
      // Use Vite's own PostCSS dependency, not a new undeclared direct dependency.
      parseCss = createRequire(require.resolve('vite'))('postcss').parse;
      resolveCss = config.createResolver({ extensions: ['.css'], mainFields: ['style'],
        conditions: ['style'], tryIndex: false, preferRelative: true });
    },
    buildStart() {
      css.clear();
      renderedCss.clear();
      // Validate supplemental hashes and server lock pins even in an empty build.
      generateNotices({ contributions: [], inventoryRoot });
    },
    async transform(code, id) {
      if (!id.split('?')[0].endsWith('.css')) return;
      const dependencies = new Set();
      await cssImports(code, id.split('?')[0], dependencies);
      css.set(id, dependencies);
    },
    renderChunk(_, chunk) {
      // Vite removes pure-CSS chunks later; retain their emitted CSS provenance.
      for (const id of chunk.moduleIds) if (css.has(id)) renderedCss.add(id);
    },
    generateBundle: {
      order: 'post',
      handler(_, bundle) {
        const asset = Object.values(bundle).find((item) => item.fileName === noticesFileName);
        if (asset?.type !== 'asset') throw new Error('Missing native Vite license inventory');
        const native = JSON.parse(typeof asset.source === 'string' ? asset.source :
          new TextDecoder('utf-8', { fatal: true }).decode(asset.source));
        if (!Array.isArray(native)) throw new Error('Invalid native Vite license inventory');
        const contributions = [];
        function add(id, kind) { contributions.push({ id, kind }); }
        function contribution(id, cssOnly = false) {
          if (id.startsWith('\0vite/') || id === '\0commonjsHelpers.js') {
            // Vite embeds the CommonJS plugin and its helper; its LICENSE includes that material.
            add(require.resolve('vite'), 'runtime');
          } else if (id.startsWith('\0') && id.includes('/node_modules/')) {
            if (!/\?commonjs(?:-|$)/.test(id)) {
              throw new Error(`Unresolved virtual package contribution: ${id}`);
            }
            add(id.slice(1), cssOnly ? 'css' : 'javascript');
          } else if (id.includes('/node_modules/')) {
            add(id, cssOnly ? 'css' : 'javascript');
          }
          for (const dependency of css.get(id) ?? []) {
            if (dependency.includes('/node_modules/')) add(dependency, 'css');
          }
        }
        for (const chunk of Object.values(bundle)) {
          if (chunk.type === 'chunk') for (const id of chunk.moduleIds) contribution(id);
        }
        if (Object.values(bundle).some((item) => item.type === 'asset' && item.fileName.endsWith('.css'))) {
          for (const id of renderedCss) contribution(id, true);
        }
        const entries = generateNotices({ contributions, inventoryRoot });
        const js = new Set(entries.filter((entry) => entry.contributions.includes('javascript'))
          .map((entry) => `${entry.name}@${entry.version}`));
        const nativeIds = new Set(native.map((entry) => {
          if (!entry || typeof entry.name !== 'string' || typeof entry.version !== 'string') {
            throw new Error('Invalid native Vite package identity');
          }
          return `${entry.name}@${entry.version}`;
        }));
        if (js.size !== nativeIds.size || [...js].some((id) => !nativeIds.has(id))) {
          throw new Error('Native JS inventory does not match emitted package owners');
        }
        asset.source = JSON.stringify(entries, null, 2) + '\n';
      },
    },
  };
}

export { noticesFileName };
