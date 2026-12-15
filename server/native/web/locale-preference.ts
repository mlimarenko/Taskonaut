import type { GeneralPreferences } from "./general-preferences"
import { saveBrowserPreference, type PreferenceStorage } from "./browser-preferences"

export type Locale = NonNullable<GeneralPreferences["locale"]>
export const localeStorageKey = "taskonaut-locale"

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

export function writePublicLocale(storage: PreferenceStorage | undefined, locale: Locale | null): boolean {
  return (locale === null || isLocale(locale)) && saveBrowserPreference(storage, localeStorageKey, locale)
}

/** Account choices never overwrite the signed-out browser preference. */
export function resolveLocale(account: unknown, publicChoice: unknown, languages: readonly string[]): Locale {
  return isLocale(account) ? account : isLocale(publicChoice) ? publicChoice : browserLocale(languages)
}

export function preferredLanguages(): readonly string[] {
  return typeof navigator === "undefined" ? ["en"] : navigator.languages?.length ? navigator.languages : [navigator.language]
}
