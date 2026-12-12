export type RebaseConflict = { path: string; saved: unknown; local: unknown }
export type RebaseChoice = "local" | "saved"
type FieldMerger<T> = (base: T, local: T, remote: T, path: string, conflicts: RebaseConflict[]) => T

export const equal = (left: unknown, right: unknown) => JSON.stringify(left) === JSON.stringify(right)

/** A long shared prefix must not hide the first difference. */
export function rebaseValuePreview(text: string, other: string, limit = 160): { preview: string; full: boolean } {
  const characters = [...text]
  if (characters.length <= limit) return { preview: text, full: false }
  const otherCharacters = [...other]
  let index = 0
  while (index < characters.length && index < otherCharacters.length && characters[index] === otherCharacters[index]) index += 1
  if (index < limit) return { preview: `${characters.slice(0, limit).join("")}…`, full: true }
  const start = Math.max(0, index - 48)
  const suffix = start + limit < characters.length ? "…" : ""
  return { preview: `…${characters.slice(start, start + limit).join("")}${suffix}`, full: true }
}

/** Structured fields stay atomic unless their contract has independently editable members. */
export function mergeFields<T extends object>(
  base: T, local: T, remote: T, path: string, conflicts: RebaseConflict[],
  mergeByField?: { [K in keyof T]?: FieldMerger<T[K]> },
): T {
  const result = { ...remote }
  const prefix = path ? `${path}.` : ""
  for (const key in local) {
    if (equal(base[key], local[key])) continue
    const fieldPath = prefix + key
    const merge = mergeByField?.[key]
    if (merge) {
      result[key] = merge(base[key], local[key], remote[key], fieldPath, conflicts)
      continue
    }
    if (!equal(base[key], remote[key]) && !equal(local[key], remote[key])) {
      conflicts.push({ path: fieldPath, saved: remote[key], local: local[key] })
    }
    result[key] = local[key]
  }
  for (const key in base) {
    if (key in local) continue
    if (!equal(base[key], remote[key])) conflicts.push({ path: prefix + key, saved: remote[key], local: undefined })
    delete result[key]
  }
  return result
}
