# Interface languages

Taskonaut uses i18next and react-i18next with bundled English and Russian
catalogs. `native/web/i18n.ts` is the localization owner. It exports `useI18n`,
the typed `t` function and `formatNumber`, `formatDate`, `formatRelativeTime`.
Components subscribe through `useI18n()`; ordinary helpers can import `t`.
Resolve labels during rendering, not when a module is imported.

`native/web/locales/{common,chat,settings,workspace,usage}.ts` export matching `en`
and `ru` maps. Keys are semantic names such as `billing.unavailable`.
Interpolation uses `{{name}}` and `{{count, number}}`; plural keys use i18next's `_one`, `_few`,
`_many`, `_other` suffixes. Pass the numeric `count` to select the plural form.
The parity test checks both keys and interpolation names. Spend & usage and
performance components extend `usage.ts`; account billing controls use the
billing entries in `settings.ts`. Standing-budget Decimal strings are rendered
exactly as supplied, without client arithmetic or numeric formatting.
Do not add a second translation dictionary or replacement engine.

The existing `GeneralPreferences` JSON object owns authenticated `locale`
(`ru`, `en`, or `null`). PATCH only the changed fields. The frontend merges
those changed fields into its current account state rather than applying an
unrelated, potentially stale preference response. API types are generated from
Pydantic; regenerate them from the complete combined backend source.
An account read started before a successful language save cannot undo that
locale. Other response fields are still adopted, and the fence never transfers
the previous actor's locale across an account or authentication-scope change.

Before sign-in, a validated `taskonaut-locale` browser preference is used.
Without an explicit choice, the first browser language selects Russian for
`ru` and English otherwise. An explicit account preference takes precedence;
an automatic account can use the public browser choice. Account choices never
overwrite the signed-out browser preference. Blocked storage only prevents
persistence, not the current page's switch. Language changes update `html lang`
without remounting the application, replacing drafts, or navigating.

Keep user text, model replies, code, logs, external provider and project names,
stored history, API identifiers and legal notices unchanged. `localizedError`
and `ApiError` localize explanations while retaining original technical details;
they do not infer a provider error's meaning from its text. Locale does not
change prompts, model selection, permission checks or workflow behavior.
For authored validation retained in form state, throw `InterfaceError` with a
catalog key and interpolation options. Keep the error object in state and format
it during rendering so a language switch also updates an existing error.
