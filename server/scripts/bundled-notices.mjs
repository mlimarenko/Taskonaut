import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const noticesFileName = 'THIRD-PARTY-LICENSES.json';
export const serverRoot = fileURLToPath(new URL('../', import.meta.url));
const materials = fileURLToPath(new URL('./bundled-notices-materials/', import.meta.url));

function object(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Invalid notices/package/lock object');
  }
  return value;
}
function text(value) {
  if (typeof value !== 'string' || !value.trim()) throw new Error('Missing legal identity/text');
  return value;
}
const json = (file) => JSON.parse(readFileSync(file, 'utf8'));
const decode = (bytes) => text(new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes));
const portable = (file) => file.split(path.sep).join('/');

export function packageRoot(id) {
  if (id.startsWith('\0')) throw new Error(`Unresolved virtual package contribution: ${id}`);
  let directory = path.dirname(id.split('?')[0]);
  while (directory !== path.dirname(directory)) {
    const manifest = path.join(directory, 'package.json');
    if (existsSync(manifest) && object(json(manifest)).name) return directory;
    directory = path.dirname(directory);
  }
  throw new Error(`Unresolved package contribution: ${id}`);
}

function legalFiles(root, relative = '', legalDirectory = false) {
  return readdirSync(path.join(root, relative), { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(relative, entry.name);
    if (entry.isDirectory()) {
      // Nested dependencies own their legal identity; do not attribute them to their parent.
      return entry.name === 'node_modules' ? [] : legalFiles(root, file,
        legalDirectory || /^(licen[cs]es?|copying|notices?)$/i.test(entry.name));
    }
    const legal = legalDirectory || /^(licen[cs]es?|copying|notices?)(?:$|[._-])/i.test(entry.name);
    if (!legal) return [];
    // A symlinked legal file is not silently dropped or followed outside its package.
    if (!entry.isFile()) throw new Error(`Unsupported legal file: ${file}`);
    return [{ file: portable(file), text: decode(readFileSync(path.join(root, file))) }];
  });
}

function legalSources(directory, packages) {
  const values = json(path.join(directory, 'sources.json'));
  if (!Array.isArray(values)) throw new Error('Invalid supplemental legal sources');
  const sources = values.map((value) => {
    const source = object(value);
    const upstream = object(source.upstream);
    const ref = text(upstream.ref);
    const url = text(upstream.url);
    const sha256 = text(upstream.sha256);
    const file = text(source.file);
    if (file === '.' || file === '..' || /[\\/]/.test(file) ||
        !/^[a-f0-9]{40}$/.test(ref) || !/^[a-f0-9]{64}$/.test(sha256)) {
      throw new Error('Invalid supplemental legal source pin/path');
    }
    const parsed = new URL(url);
    if (parsed.protocol !== 'https:' || !parsed.pathname.split('/').includes(ref)) {
      throw new Error('Supplemental legal source must use an immutable HTTPS ref');
    }
    const name = text(source.name);
    const version = text(source.version);
    const integrity = text(source.integrity);
    const locked = object(packages[`node_modules/${name}`]);
    if (locked.version !== version || locked.integrity !== integrity) {
      throw new Error(`Supplemental legal source identity mismatch for ${name}@${version}`);
    }
    const bytes = readFileSync(path.join(directory, file));
    if (createHash('sha256').update(bytes).digest('hex') !== sha256) {
      throw new Error(`Supplemental legal source hash mismatch: ${file}`);
    }
    return { name, version, integrity, upstream: { ref, url, sha256 },
      provenance: text(source.provenance), text: decode(bytes) };
  });
  if (new Set(sources.map((source) => source.name)).size !== sources.length) {
    throw new Error('Duplicate supplemental legal source');
  }
  return sources;
}

/** Generate notices only for concrete emitted owners, never the whole npm inventory.
 * Contributions are { id: absoluteModulePath, kind: 'javascript' | 'css' | 'runtime' }.
 * The caller must obtain them from the emitted bundle, including preprocessed CSS edges.
 */
export function generateNotices({ contributions, inventoryRoot = serverRoot,
  materialsDirectory = materials }) {
  const lock = object(json(path.join(inventoryRoot, 'package-lock.json')));
  const packages = object(lock.packages);
  const sources = legalSources(materialsDirectory, packages);
  const owners = new Map();
  for (const contribution of contributions) {
    const { id, kind } = object(contribution);
    if (!['javascript', 'css', 'runtime'].includes(kind) || !path.isAbsolute(text(id))) {
      throw new Error('Invalid emitted contribution');
    }
    const root = packageRoot(id);
    const key = portable(path.relative(inventoryRoot, root));
    if (key.startsWith('../') || !key.startsWith('node_modules/')) {
      throw new Error(`Package contribution outside npm inventory: ${id}`);
    }
    const owner = owners.get(root) ?? { root, key, contributions: new Set() };
    owner.contributions.add(kind);
    owners.set(root, owner);
  }
  return [...owners.values()].map(({ root, key, contributions: kinds }) => {
    const data = object(json(path.join(root, 'package.json')));
    const name = text(data.name);
    const version = text(data.version);
    const identifier = text(data.license);
    const identity = object(packages[key]);
    if (!key.endsWith(`node_modules/${name}`) || identity.version !== version) {
      throw new Error(`Unresolved lock identity for ${name}@${version} (${key})`);
    }
    const integrity = text(identity.integrity);
    const resolved = text(identity.resolved);
    if (!/^sha(?:256|384|512)-[A-Za-z0-9+/]+={0,2}$/.test(integrity) ||
        new URL(resolved).protocol !== 'https:') {
      throw new Error(`Invalid lock provenance for ${name}@${version}`);
    }
    const files = legalFiles(root).sort((a, b) => a.file.localeCompare(b.file));
    const supplement = sources.find((source) => source.name === name);
    if (supplement) {
      if (supplement.version !== version || supplement.integrity !== integrity) {
        throw new Error(`Supplemental legal source identity mismatch for ${name}@${version}`);
      }
      if (files.some((entry) => /^(licen[cs]e|copying)/i.test(path.basename(entry.file)))) {
        throw new Error(`Unneeded supplemental legal source for ${name}@${version}`);
      }
      files.push({ file: 'LICENSE', text: supplement.text });
    }
    if (!files.some((entry) => entry.file.split('/').some((part) => /^(licen[cs]e|copying)/i.test(part)))) {
      throw new Error(`Missing upstream license for ${name}@${version}`);
    }
    return { name, version, identifier, integrity, resolved, packagePath: key,
      contributions: [...kinds].sort(), files,
      ...(supplement ? { legalSource: { integrity: supplement.integrity,
        upstream: supplement.upstream, provenance: supplement.provenance } } : {}) };
  }).sort((a, b) => `${a.name}@${a.version}:${a.packagePath}`.localeCompare(`${b.name}@${b.version}:${b.packagePath}`));
}
