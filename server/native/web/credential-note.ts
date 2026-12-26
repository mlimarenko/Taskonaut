import { catalogs, t } from "./i18n"

/** Translate only the known inventory message; other server notes stay verbatim. */
export function localizedCredentialNote(note: string): string {
  return note === catalogs.en["settings.credentialsSavedAccessNote"] ? t("settings.credentialsSavedAccessNote") : note
}
