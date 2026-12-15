import { publicStorage, saveBrowserPreference } from "./browser-preferences"

export type Appearance = "light" | "dark"

const storageKey = "taskonaut-appearance"
const changeEvent = "taskonaut:appearance-change"

function savedAppearance(): Appearance | undefined {
  try { return localStorage.getItem(storageKey) === "light" ? "light" : "dark" }
  catch { return undefined }
}

export function currentAppearance(): Appearance {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark"
}

function applyAppearance(appearance: Appearance) {
  const root = document.documentElement
  root.dataset.theme = appearance
  root.classList.toggle("dark", appearance === "dark")
  root.style.colorScheme = appearance
  document.querySelector('meta[name="color-scheme"]')?.setAttribute("content", appearance)
  const canvas = getComputedStyle(root).getPropertyValue("--ui-canvas").trim()
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", canvas || (appearance === "light" ? "#ffffff" : "#111111"))
  window.dispatchEvent(new Event(changeEvent))
}

export function initializeAppearance() {
  applyAppearance(savedAppearance() ?? currentAppearance())
  // The mobile drawer unmounts its toggle while the page is still visible.
  window.addEventListener("storage", event => {
    if (event.key !== storageKey && event.key !== null) return
    if (event.storageArea !== publicStorage()) return
    const saved = savedAppearance()
    if (saved) applyAppearance(saved)
  })
}

export function setAppearance(appearance: Appearance): boolean {
  applyAppearance(appearance)
  return saveBrowserPreference(publicStorage(), storageKey, appearance)
}

export function subscribeAppearance(onChange: () => void) {
  window.addEventListener(changeEvent, onChange)
  return () => window.removeEventListener(changeEvent, onChange)
}
