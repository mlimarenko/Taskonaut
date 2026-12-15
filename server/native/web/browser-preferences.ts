export type PreferenceStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

export function publicStorage(): Storage | undefined {
  try { return globalThis.localStorage } catch { return undefined }
}

export function saveBrowserPreference(storage: PreferenceStorage | undefined, key: string, value: string | null): boolean {
  if (!storage) return false
  try {
    if (value === null) storage.removeItem(key)
    else storage.setItem(key, value)
    return storage.getItem(key) === value
  } catch { return false }
}
