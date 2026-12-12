/** The API counts Unicode code points, not UTF-16 units. */
export const remoteListSearchLimit = 200

export function remoteListSearchTooLong(value: string): boolean {
  const term = value.trim()
  return term.length > remoteListSearchLimit * 2 || [...term].length > remoteListSearchLimit
}
