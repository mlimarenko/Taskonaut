import React, { useEffect, useState } from "react"
import { Eye, EyeOff } from "lucide-react"
import { Button, Field, Input, TextField } from "@/components/ui"
import { getAuthConfig, getMe, loginWithPassword, startOidcSignIn, type AuthConfig, type Me } from "./generated/api"
import { appBrand, BrandIdentity, useDocumentTitle } from "./brand"
import { SpaceBackdrop } from "./space-backdrop"
import { AppearanceToggle } from "./appearance-toggle"
import { LanguageSelector } from "./language-selector"
import { UtilityAction } from "./utility-action"
import { localizedError, t as translate, useI18n } from "./i18n"
import { en as chatEn } from "./locales/chat"

class UiIssue extends Error {
  constructor(readonly key: "chat.invalidSignInDestination") { super(chatEn[key]) }
  localizedMessage(): string { return translate(this.key) }
}

const issueText = localizedError

export function navigateAuth(value: string, sameOrigin = false) {
  const url = new URL(value, location.origin)
  if (url.username || url.password || (sameOrigin ? url.origin !== location.origin : url.protocol !== "https:" && url.origin !== location.origin)) throw new UiIssue('chat.invalidSignInDestination')
  location.assign(url.href)
}
export function Login({ onLogin, notice }: { onLogin: (me: Me) => void; notice: "policy" | "password" | null }) {
  const { t } = useI18n()
  useDocumentTitle()
  const [config, setConfig] = useState<AuthConfig | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState<"password" | "oidc" | null>(null)
  const [showPassword, setShowPassword] = useState(false)
  const [failedMethod, setFailedMethod] = useState<"password" | "oidc" | null>(null)
  const [callbackFailed, setCallbackFailed] = useState(() => new URLSearchParams(location.search).getAll("signin").includes("failed"))
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const url = new URL(location.href)
    if (!url.searchParams.getAll("signin").includes("failed")) return
    url.searchParams.delete("signin", "failed")
    history.replaceState(history.state, "", `${url.pathname}${url.search}${url.hash}`)
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    setError(null)
    void getAuthConfig({ signal: controller.signal }).then(({ data: value }) => { if (!controller.signal.aborted) setConfig(value) }, reason => { if (!controller.signal.aborted) setError(reason) })
    return () => controller.abort()
  }, [retry])
  return <main className="login-screen">
    <section className="login" aria-labelledby="login-title">
    <header className="login-header">
      <div className="login-chrome">
        <BrandIdentity size={28} />
        <div className="login-tools"><LanguageSelector /><AppearanceToggle /></div>
      </div>
      <h1 id="login-title">{t('chat.signInTitle')}</h1>
    </header>
    {notice === "policy" && <p role="status">{t('chat.signInPolicyApplied')}</p>}
    {notice === "password" && <p role="status">{t('chat.signInPasswordChanged')}</p>}
    {!config && !error && <p role="status">{t('chat.loadingSignIn')}</p>}
    {config?.password_enabled && <form className="login-password" onSubmit={async event => {
      event.preventDefault(); if (busy) return; setBusy("password"); setError(null); setFailedMethod(null); setCallbackFailed(false)
      const form = new FormData(event.currentTarget)
      try {
        await loginWithPassword({ body: {
          username: String(form.get("username") ?? ""),
          password: String(form.get("password") ?? ""),
        } })
        onLogin((await getMe()).data)
      } catch (reason) { setError(reason); setFailedMethod("password") } finally { setBusy(null) }
    }}>
      <TextField label={t('chat.username')} name="username"
        autoComplete="username" required autoFocus={!config.oidc_enabled} disabled={busy !== null} />
      <Field id="login-password" label={t('chat.password')}
        required error={error != null && failedMethod === "password" ? <span role="alert">{t('chat.passwordSignInFailed')}</span> : undefined}>
        {control => <div className="login-password-input">
          <Input {...control} name="password" type={showPassword ? "text" : "password"}
            autoComplete="current-password" disabled={busy !== null} />
          <UtilityAction type="button" label={t(showPassword ? 'chat.hidePassword' : 'chat.showPassword')}
            aria-controls={control.id} disabled={busy !== null} onClick={() => setShowPassword(value => !value)}>
            {showPassword ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
          </UtilityAction>
        </div>}
      </Field>
      <Button className="login-action" type="submit" disabled={busy !== null}>{busy === "password" ? t('chat.signingIn') : t('chat.signIn')}</Button>
    </form>}
    {config?.password_enabled && config.oidc_enabled && <div className="login-divider">{t('chat.signInAlternative')}</div>}
    {config?.oidc_enabled && <Button variant={config.password_enabled ? "outline" : "default"} className="login-action" disabled={busy !== null} onClick={async () => {
      if (busy) return
      setBusy("oidc"); setError(null); setFailedMethod(null); setCallbackFailed(false)
      try { const { data: result } = await startOidcSignIn({ body: { return_to: "/" } }); navigateAuth(result.url) }
      catch (reason) { setError(reason); setFailedMethod("oidc"); setBusy(null) }
    }}>{busy === "oidc" ? t('chat.signingIn') : t('chat.continueWith', { name: config.oidc_display_name })}</Button>}
    {config?.access_enabled && <><p>{t('chat.accessSignIn')}</p><Button className="login-action" onClick={() => location.reload()}>{t('chat.continueWorkspace')}</Button></>}
    {config && !config.password_enabled && !config.oidc_enabled && !config.access_enabled && <p>{t('chat.noSignIn')}</p>}
    {callbackFailed && <p className="error" role="alert">{t('chat.ssoSignInFailed')}</p>}
    {error != null && failedMethod !== "password" && <p className="error" role="alert">{t(failedMethod === "oidc" ? 'chat.ssoSignInFailed' : 'chat.signInOptionsFailed')}</p>}
    {!config && error != null && <Button className="login-action" variant="outline" onClick={() => setRetry(value => value + 1)}>{t('chat.retrySignIn')}</Button>}
  </section></main>
}
