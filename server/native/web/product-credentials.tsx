import React, { useEffect, useId, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { csrfToken } from "./api"
import { getCredentialRequest, resolveCredentialRequest, type CredentialAccessRequestDetail, type ResolveWritable } from "./generated/api"
import { useI18n, localizedError } from "./i18n"
import "./settings.css"

const credentialScope = (value: string): value is "personal" | "organization" => value === "personal" || value === "organization"
const credentialLifetime = (value: string): value is "session" | "persistent" => value === "session" || value === "persistent"
type FormError = { key: "chat.credentialChooseAccess" | "chat.credentialFieldsRequired" | "chat.credentialInvalidExpiry" | "chat.credentialFileSize" | "chat.credentialFileRead" } | { reason: unknown }

/** The caller passes only the server-authored request_id from deferred-call metadata. */
export function ProductCredentialRequest({ requestId, onResolved }: { requestId: string; onResolved: () => void | Promise<void> }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false), [version, setVersion] = useState(0)
  const [resource, setResource] = useState<CredentialAccessRequestDetail | null>(null)
  const [loading, setLoading] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState<FormError | null>(null)
  const [selected, setSelected] = useState("__new__"), [scope, setScope] = useState(""), [lifetime, setLifetime] = useState("")
  const [label, setLabel] = useState(""), [expires, setExpires] = useState(""), [value, setValue] = useState("")
  const [fields, setFields] = useState<Record<string, string>>({})
  const pending = useRef(false), mounted = useRef(true), file = useRef<HTMLInputElement>(null)
  const id = useId()
  const clearValues = () => { setValue(""); setFields({}); if (file.current) file.current.value = "" }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  useEffect(() => {
    const revoked = () => { clearValues(); setResource(null); setOpen(false) }
    window.addEventListener("taskonaut:access-changed", revoked)
    window.addEventListener("taskonaut:signed-out", revoked)
    return () => { window.removeEventListener("taskonaut:access-changed", revoked); window.removeEventListener("taskonaut:signed-out", revoked) }
  }, [])
  useEffect(() => {
    if (!open) return
    const controller = new AbortController(), auth = csrfToken()
    setLoading(true); setError(null); setResource(null); clearValues()
    void getCredentialRequest({ path: { identity: requestId }, signal: controller.signal }).then(({ data: result }) => {
      if (!controller.signal.aborted && csrfToken() === auth) {
        setResource(result); setSelected(result.scopes.length ? "__new__" : result.credentials[0]?.id || "__new__")
        setScope(""); setLifetime(""); setLabel(result.name); setExpires("")
      }
    }, reason => { if (!controller.signal.aborted && csrfToken() === auth) setError({ reason }) }).finally(() => {
      if (!controller.signal.aborted && csrfToken() === auth) setLoading(false)
    })
    return () => controller.abort()
  }, [open, requestId, version])

  const resolve = async (decline: boolean) => {
    if (!resource || pending.current) return
    const auth = csrfToken()
    setError(null)
    let body: ResolveWritable = { generation: resource.generation, decision: decline ? "decline" : "provide" }
    if (!decline) {
      if (selected !== "__new__") body.secret_id = selected
      else {
        if (!credentialScope(scope) || !credentialLifetime(lifetime)) { setError({ key: 'chat.credentialChooseAccess' }); return }
        if (resource.provider === "generic" && resource.format === "env" && !resource.input_fields.length) {
          setError({ key: 'chat.credentialFieldsRequired' }); return
        }
        const supplied = resource.provider === "generic" && resource.format === "env" ? JSON.stringify(
          Object.fromEntries(resource.input_fields.filter(field => fields[field.name]).map(field => [field.name, fields[field.name]])),
        ) : value
        const expiration = expires ? new Date(expires) : null
        if (expiration && !Number.isFinite(expiration.valueOf())) { setError({ key: 'chat.credentialInvalidExpiry' }); return }
        body = { ...body, scope, lifetime, label, value: supplied, expires_at: expiration?.toISOString() ?? "" }
      }
    }
    pending.current = true; setBusy(true)
    try {
      await resolveCredentialRequest({ path: { identity: requestId }, body })
      if (mounted.current && csrfToken() === auth) { clearValues(); setOpen(false); await onResolved() }
    } catch (reason) {
      if (mounted.current && csrfToken() === auth) setError({ reason })
    } finally { pending.current = false; if (mounted.current && csrfToken() === auth) setBusy(false) }
  }

  const choice = (name: string, current: string, change: (value: string) => void, options: { value: string; label: string }[]) =>
    <Select value={current} onValueChange={change} disabled={busy}><SelectTrigger aria-label={name}><SelectValue placeholder={t('chat.chooseOption', { name })} /></SelectTrigger><SelectContent className="native-settings-select">{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select>

  return <Dialog open={open} onOpenChange={next => { if (!pending.current) { if (!next) clearValues(); setOpen(next) } }}>
    <DialogTrigger asChild><Button type="button" variant="outline">{t('chat.reviewAccess')}</Button></DialogTrigger>
    <DialogContent className="native-settings-dialog" onEscapeKeyDown={event => { if (pending.current) event.preventDefault() }}>
      <DialogHeader><DialogTitle>{t('chat.provideAccessTitle')}</DialogTitle><DialogDescription>{t('chat.credentialDescription')}</DialogDescription></DialogHeader>
      {loading && <p role="status">{t('chat.loadingRequest')}</p>}
      {error && <p className="ns-error" role="alert">{'key' in error ? t(error.key) : localizedError(error.reason)}<Button type="button" variant="outline" disabled={busy} onClick={() => setVersion(previous => previous + 1)}>{t('chat.reloadRequest')}</Button></p>}
      {resource && <form className="ns-fields" onSubmit={event => { event.preventDefault(); event.stopPropagation(); void resolve(false) }}>
        <p>{resource.reason}</p>
        {resource.note && <p className="ns-muted">{resource.note}</p>}
        {resource.setup_instructions && <p>{resource.setup_instructions}</p>}
        {!resource.can_resolve ? <p role="status">{t('chat.credentialStatus', { status: resource.status === 'pending' ? t('chat.credentialPending') : resource.status === 'provided' ? t('chat.credentialProvided') : resource.status === 'satisfied' ? t('chat.credentialSatisfied') : resource.status === 'declined' ? t('chat.credentialDeclined') : resource.status })}</p> : <>
          {resource.credentials.length > 0 && <div className="ns-field"><label>{t('chat.credentialSource')}</label>{choice(t('chat.credentialSource'), selected, next => { clearValues(); setSelected(next) }, [
            ...(resource.scopes.length ? [{ value: "__new__", label: t('chat.provideNewAccess') }] : []),
            ...resource.credentials.map(item => ({ value: item.id, label: `${item.label} · ${item.scope === 'personal' ? t('chat.scopePersonal') : item.scope === 'organization' ? t('chat.scopeOrganization') : item.scope} · ${item.lifetime === 'session' ? t('chat.thisSession') : item.lifetime === 'persistent' ? t('chat.futureSessions') : item.lifetime}` })),
          ])}</div>}
          {selected === "__new__" && resource.scopes.length > 0 && <>
            <div className="ns-field"><label htmlFor={`${id}-label`}>{t('chat.credentialName')}</label><Input id={`${id}-label`} required maxLength={80} value={label} disabled={busy} onChange={event => setLabel(event.target.value)} /></div>
            {resource.provider === "generic" && resource.format === "env" ? resource.input_fields.map(field => <div className="ns-field" key={field.name}>
              <label htmlFor={`${id}-${field.name}`}>{field.label}</label><Input id={`${id}-${field.name}`} type={field.secret ? "password" : "text"} autoComplete="off" required={field.required} maxLength={32768} disabled={busy} value={fields[field.name] ?? ""} onChange={event => setFields(previous => ({ ...previous, [field.name]: event.target.value }))} />
            </div>) : resource.format === "file" ? <div className="ns-field"><label htmlFor={`${id}-file`}>{t('chat.credentialFile')}</label><Input ref={file} id={`${id}-file`} type="file" required disabled={busy} onChange={async event => {
              const selectedFile = event.target.files?.[0]
              setValue("")
              if (!selectedFile) return
              if (selectedFile.size > 128 * 1024) { setError({ key: 'chat.credentialFileSize' }); return }
              const auth = csrfToken()
              try {
                const text = await selectedFile.text()
                if (mounted.current && csrfToken() === auth && file.current?.files?.[0] === selectedFile) setValue(text)
              } catch { if (mounted.current && csrfToken() === auth) setError({ key: 'chat.credentialFileRead' }) }
            }} /></div> : <div className="ns-field"><label htmlFor={`${id}-value`}>{t('chat.accessKey')}</label><Input id={`${id}-value`} type="password" autoComplete="new-password" required disabled={busy} value={value} onChange={event => setValue(event.target.value)} /></div>}
            <div className="ns-field"><label>{t('chat.whoCanUse')}</label>{choice(t('chat.sharing'), scope, setScope, resource.scopes.map(item => ({ value: item, label: item === "personal" ? t('chat.onlyMe') : t('chat.scopeOrganization') })))}</div>
            <div className="ns-field"><label>{t('chat.saveFor')}</label>{choice(t('chat.lifetime'), lifetime, setLifetime, resource.lifetimes.map(item => ({ value: item, label: item === "session" ? t('chat.thisSession') : t('chat.futureSessions') })))}</div>
            <div className="ns-field"><label htmlFor={`${id}-expires`}>{t('chat.expiry')}</label><Input id={`${id}-expires`} type="datetime-local" value={expires} disabled={busy} onChange={event => setExpires(event.target.value)} /></div>
            {resource.name === "webhook-signing-secret" && <p className="ns-field-hint">{t('chat.webhookSecretHint')}</p>}
          </>}
          <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={busy} onClick={() => void resolve(true)}>{t('chat.decline')}</Button><Button type="submit" disabled={busy || (selected === "__new__" && (!resource.scopes.length || (resource.format === "file" && !value)))}>{busy ? t('chat.saving') : t('chat.provideAccess')}</Button></div>
        </>}
        <Button type="button" variant="ghost" disabled={busy} onClick={() => { clearValues(); setOpen(false) }}>{t('chat.close')}</Button>
      </form>}
    </DialogContent>
  </Dialog>
}
