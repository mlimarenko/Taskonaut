import type { GeneralPreferences } from "./general-preferences"

export type Locale = NonNullable<GeneralPreferences["locale"]>
export const localeStorageKey = "taskonaut-locale"
type LocaleStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

export function isLocale(value: unknown): value is Locale {
  return value === "ru" || value === "en"
}

export function browserLocale(languages: readonly string[]): Locale {
  const first = languages[0]?.toLowerCase().split(/[-_]/)[0]
  return first === "ru" ? "ru" : "en"
}

export function readPublicLocale(storage: Pick<Storage, "getItem"> | undefined): Locale | null {
  try {
    const value = storage?.getItem(localeStorageKey)
    return isLocale(value) ? value : null
  } catch { return null }
}

export function writePublicLocale(storage: LocaleStorage | undefined, locale: Locale | null): void {
  try {
    if (locale === null) storage?.removeItem(localeStorageKey)
    else if (isLocale(locale)) storage?.setItem(localeStorageKey, locale)
  } catch { /* A blocked browser store must not prevent this page's language switch. */ }
}

/** Account choices never overwrite the signed-out browser preference. */
export function resolveLocale(account: unknown, publicChoice: unknown, languages: readonly string[]): Locale {
  return isLocale(account) ? account : isLocale(publicChoice) ? publicChoice : browserLocale(languages)
}

export function publicStorage(): Storage | undefined {
  try { return globalThis.localStorage } catch { return undefined }
}

export function preferredLanguages(): readonly string[] {
  return typeof navigator === "undefined" ? ["en"] : navigator.languages?.length ? navigator.languages : [navigator.language]
}
