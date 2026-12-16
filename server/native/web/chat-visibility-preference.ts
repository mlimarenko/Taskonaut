import { publicStorage, saveBrowserPreference } from "./browser-preferences"

function storageKey(userId: string): string | null {
  return userId ? `taskonaut:chat-visibility:${userId}` : null
}

export function readChatVisibility(userId: string): "private" | "shared" | null {
  const key = storageKey(userId)
  if (!key) return null
  try {
    const value = publicStorage()?.getItem(key)
    return value === "private" || value === "shared" ? value : null
  } catch {
    return null
  }
}

export function rememberChatVisibility(userId: string, visibility: "private" | "shared"): boolean {
  const key = storageKey(userId)
  return key !== null && saveBrowserPreference(publicStorage(), key, visibility)
}
