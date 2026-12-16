import { useEffect, useLayoutEffect, useRef, useState } from "react"
import { ArrowLeft, ArrowRight, Check, Pencil, Plus, Trash2 } from "lucide-react"
import { Button, Checkbox } from "@/components/ui"
import { TextField } from "@/components/ui/field"
import { Notice } from "@/components/ui/alert"
import {
  discoverToolbox, getToolboxSettings, previewToolbox, publishToolbox, type OrganizationConnection,
  type Query, type RemoteToolOutput, type ToolboxCatalog, type ToolboxDiscoverWritable, type ToolboxPreview,
  type ToolboxProfile, type ToolboxSettings,
} from "./generated/api"
import { catalogs, useI18n } from "./i18n"
import { Choice } from "./settings-choice"
import { useMutation, useResource } from "./settings-state"
import { SourceHeading, SourcePicker, useToolboxProfiles } from "./toolbox-catalog"
import { QueryEditor, Results, SourceBody } from "./toolbox-query"

type Source = ToolboxDiscoverWritable["source"]
type Options = Record<string, string>
type EditorProps = {
  connection: OrganizationConnection
  initialEngine?: string
  onDone: () => void
  onBack: () => void
  onBusyChange: (busy: boolean) => void
}

function engineOf(source: ToolboxSettings["source"]) {
  return source?.kind === "managed" ? source.engine : source?.kind
}

function initialOptions(source: ToolboxSettings["source"], profile?: ToolboxProfile): Options {
  if (source?.kind === "managed") return source.options
  if (source?.kind === "remote") return { base_url: source.base_url, toolset: source.toolset }
  if (source?.kind === "postgres") return {
    host: source.host, port: String(source.port ?? 5432), database: source.database,
    username: source.username, sslmode: source.sslmode ?? "verify-full",
  }
  return Object.fromEntries(profile?.fields.map(field => [field.key, field.default ?? ""]) ?? [])
}

function requestSource(engine: string, values: Options, credential?: string): Source {
  if (engine === "remote") return { kind: "remote", base_url: values.base_url, toolset: values.toolset, token: credential }
  if (engine === "postgres") {
    const { host, port, username, database, sslmode } = values
    return { kind: "postgres", host, port: Number(port), database, username, password: credential,
      sslmode: sslmode === "disable" || sslmode === "require" ? sslmode : "verify-full" }
  }
  return { kind: "managed", engine, options: values, credential }
}

export function ToolboxSettingsEditor(props: EditorProps) {
  const { t } = useI18n()
  const id = props.connection.id
  const settings = useResource(`toolbox:${id}`, signal => getToolboxSettings({ path: { instance_id: id }, signal }).then(r => r.data))
  const profiles = useToolboxProfiles(true)
  const [picked, setPicked] = useState<string>()
  const [choosing, setChoosing] = useState(false)
  const [busy, setBusy] = useState(false)
  const { onBusyChange } = props
  useEffect(() => { onBusyChange(busy); return () => onBusyChange(false) }, [busy, onBusyChange])
  const engine = picked ?? engineOf(settings.data?.source ?? null) ?? props.initialEngine
  const focus = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!focus.current) return
    const dialog = focus.current.closest('[role="dialog"]')
    if (dialog) dialog.scrollTop = 0
    if (choosing) focus.current.querySelector<HTMLInputElement>('input[type=search]')?.focus()
    else if (picked) focus.current.querySelector<HTMLElement>("button")?.focus()
  }, [choosing, picked])
  if (settings.loading || profiles.loading) return <p role="status">{t("settings.loading")}</p>
  if (!settings.data || !profiles.data) return <>
    <Notice error>{settings.error || profiles.error}</Notice>
    <Button variant="outline" onClick={() => { settings.refresh(); profiles.refresh() }}>{t("settings.tryAgain")}</Button>
  </>
  const profile = profiles.data.find(item => item.engine === engine)
  const heading = engine && <SourceHeading engine={engine} profiles={profiles.data} disabled={busy} onChange={() => setChoosing(true)} />
  return <div ref={focus} className="ns-source-editor">
    {(!engine || choosing) && <SourcePicker resource={profiles} onBack={engine ? () => setChoosing(false) : props.onBack}
      onPick={key => { setPicked(key); setChoosing(false) }} />}
    {engine && <div className="ns-source-form" hidden={choosing}>
      {engine !== "remote" && !profile ? <>{heading}<Notice error>{t("toolbox.unavailable")}</Notice></>
        : <SourceForm key={engine} {...props} saved={settings.data} engine={engine} profile={profile} onBusyChange={setBusy} heading={heading} />}
    </div>}
  </div>
}

function SourceForm({ connection, saved, profile, engine, onBusyChange, onDone, onBack, heading }: EditorProps & {
  saved: ToolboxSettings; engine: string; profile?: ToolboxProfile; heading: React.ReactNode
}) {
  const { t } = useI18n()
  const mutation = useMutation()
  const existing = engineOf(saved.source) === engine
  const original = initialOptions(existing ? saved.source : null, profile)
  const [values, setValues] = useState(original)
  const [secret, setSecret] = useState("")
  const [catalog, setCatalog] = useState<ToolboxCatalog>()
  const [queries, setQueries] = useState(existing ? saved.queries : [])
  const [selection, setSelection] = useState(existing ? saved.tools : undefined)
  const [editing, setEditing] = useState<number | null>(null)
  const [preview, setPreview] = useState<{ name: string; rows: ToolboxPreview["rows"] }>()
  const [reading, setReading] = useState(false)
  const [fileError, setFileError] = useState(false)
  const busy = mutation.busy || reading
  const same = existing && Object.entries(original).every(([key, value]) => values[key] === value)
  const path = { instance_id: connection.id }
  const source = requestSource(engine, values, secret || undefined)
  const section = useRef<HTMLHeadingElement>(null)
  useLayoutEffect(() => {
    if (catalog) section.current?.focus()
  }, [catalog, editing])
  useEffect(() => { onBusyChange(busy); return () => onBusyChange(false) }, [busy, onBusyChange])
  const reset = () => { mutation.reset(); setPreview(undefined); setEditing(null) }
  const update = (key: string, value: string) => {
    reset()
    setValues(current => ({ ...current, [key]: value }))
    setQueries([])
    setSelection(undefined)
  }
  const discover = () => {
    let result: ToolboxCatalog
    void mutation.run(async () => { result = (await discoverToolbox({ path, body: { source } })).data }, () => {
      setCatalog(result)
      setSelection(current => result.tools.filter(tool => current
        ? current.some(item => item.name === tool.name && (!item.read_only || tool.read_only))
        : !saved.source && profile?.sql === true))
    })
  }
  const test = (query: Query | string, args: Record<string, unknown>) => {
    if (source.kind === "remote") return
    setPreview(undefined)
    let result: ToolboxPreview
    void mutation.run(async () => { result = (await previewToolbox({ path, body: { source, query, arguments: args } })).data },
      () => setPreview({ name: typeof query === "string" ? query : query.name, rows: result.rows }))
  }
  const remote = engine === "remote"
  const sql = profile?.sql === true
  const selected = selection ?? []
  const publish = () => void mutation.run(() => publishToolbox({ path, body: {
    source, tools: selected, queries, generation: connection.generation,
  } }), onDone)
  if (!catalog) return <form onSubmit={event => {
    event.preventDefault()
    if (!busy && !fileError && (same || secret)) discover()
  }}>
    <fieldset className="ns-enrollment-fields" disabled={busy}>
      <SourceBody error={mutation.error}>
        {heading}
        <div className="ns-source-fields">
          {remote ? <>
            <TextField required label={t("toolbox.url")} type="url" value={values.base_url ?? ""} placeholder="https://toolbox.example.com"
              onChange={event => update("base_url", event.target.value)} />
            <TextField required label={t("toolbox.toolset")} value={values.toolset ?? ""} onChange={event => update("toolset", event.target.value)} />
          </> : profile?.fields.map(field => {
            const key = field.key
            const labelKey = `toolbox.${key}` as keyof typeof catalogs.en
            const label = key === "table" ? t("toolbox.sourceTable") : labelKey in catalogs.en ? t(labelKey) : key
            return field.choices?.length ? <div className="ns-field" key={key}>
              <label>{label}</label>
              <Choice label={label} disabled={busy} value={values[key]} onChange={value => update(key, value)}
                options={field.choices.map(value => ({ value, label: value }))} />
            </div> : <TextField key={key} label={label} required={field.required !== false} autoComplete="off" spellCheck={false}
              {...(key === "port" ? { type: "number", min: 1, max: 65535 } : {})}
              value={values[key]} onChange={event => update(key, event.target.value)} />
          })}
          {profile?.google ? <TextField label={t("toolbox.googleKey")} required={!same} type="file" accept=".json,application/json"
            error={fileError && t("toolbox.keyInvalid")} onChange={async event => {
              const file = event.target.files?.[0]
              setSecret(""); setFileError(false); reset()
              if (!file) return
              setReading(true)
              try {
                if (file.size > 8192) throw Error()
                const text = await file.text()
                if (JSON.parse(text)?.type !== "service_account") throw Error()
                setSecret(text)
              } catch { setFileError(true) } finally { setReading(false) }
            }} /> : <TextField label={t(remote ? "toolbox.token" : "toolbox.password")} type="password" autoComplete="new-password"
            value={secret} required={!same} onChange={event => { reset(); setSecret(event.target.value) }} />}
        </div>
        {same && <p className="ns-field-hint">{t("toolbox.secretHelp")}</p>}
        {profile?.google && profile.sql && <p className="ns-field-hint">{t("toolbox.iamHelp")}</p>}
      </SourceBody>
      <div className="ns-dialog-actions">
        <Button type="button" variant="ghost" onClick={onBack}>{t("toolbox.access")}</Button>
        <Button type="submit" disabled={busy || fileError}>{t(mutation.busy ? "toolbox.checking" : "toolbox.discover")}<ArrowRight /></Button>
      </div>
    </fieldset>
  </form>

  const conflicts = selected.filter(tool => queries.some(query => query.name === tool.name)).map(tool => tool.name)
  const canPublish = conflicts.length === 0 && (selected.length > 0 || queries.length > 0)
  const toggle = (tool: RemoteToolOutput, checked: boolean) => setSelection(
    checked ? [...selected, tool] : selected.filter(item => item.name !== tool.name))
  const header = <>
    <div className="ns-source-heading">
      <Button variant="ghost" disabled={busy || editing !== null} onClick={() => {
        reset()
        if (profile?.google) setSecret("")
        setCatalog(undefined)
      }}><ArrowLeft />{t("toolbox.connection")}</Button>
      <span className="ns-source-checked" role="status"><Check />{profile?.label ?? t("toolbox.remote")} · {t("toolbox.connected")}</span>
    </div>
    <h3 ref={section} tabIndex={-1}>{t(editing !== null ? queries[editing] ? "toolbox.editQuery" : "toolbox.newQuery" : "toolbox.allowedTools")}</h3>
  </>
  return <fieldset className="ns-enrollment-fields" disabled={busy}>
    {sql && editing !== null ? <QueryEditor key={editing} query={queries[editing]} relations={catalog.relations}
      header={header} requestError={mutation.error}
      busy={busy} names={[...queries.filter((_, i) => i !== editing).map(q => q.name), ...selected.map(tool => tool.name)]}
      onTest={test} onChange={() => { mutation.reset(); setPreview(undefined) }} rows={preview?.rows}
      onCancel={reset} onSave={query => {
        setQueries(current => current[editing] ? current.map((item, index) => index === editing ? query : item) : [...current, query])
        reset()
      }} /> : <>
      <SourceBody error={mutation.error}>
        {header}
        {!catalog.tools.length && <p role="status">{t("toolbox.noTools")}</p>}
        {remote && existing && saved.tools.some(tool => tool.read_only) && <Notice>{t("toolbox.reselectRemote")}</Notice>}
        {catalog.tools.map(tool => {
          const checked = selected.some(item => item.name === tool.name)
          const description = `toolbox.read.${tool.name}` as keyof typeof catalogs.en
          const label = !remote && tool.name === "execute_sql" ? t(engine === "spanner" ? "toolbox.spannerSql" : "toolbox.executeSql")
            : !remote && description in catalogs.en ? t(description) : tool.description
          return <div key={tool.name}>
            <div className="ns-source-line">
              <label className="check-label"><Checkbox checked={checked} disabled={busy || !checked && selected.length >= 100}
                onChange={event => toggle(tool, event.target.checked)} />
                <span><strong>{tool.name}</strong><span className="ns-field-hint">{label}</span></span>
              </label>
              {!remote && tool.name !== "execute_sql" && <Button variant="outline" onClick={() => test(tool.name, {})}>{t("toolbox.previewTool")}</Button>}
            </div>
            {preview?.name === tool.name && <Results rows={preview.rows} />}
          </div>
        })}
        {sql && <>
          {conflicts.length > 0 && <Notice error>{t("toolbox.nameConflict", { name: conflicts.join(", ") })}</Notice>}
          {catalog.relations.length > 0 && <p className="ns-field-hint">{t("toolbox.queriesOptional")}</p>}
          {queries.map((query, index) => <div key={query.name} className="ns-source-line">
            <div><strong>{query.name}</strong><p className="ns-field-hint">{query.schema_name}.{query.table} · {query.columns.join(", ")}</p></div>
            <Button variant="outline" onClick={() => { reset(); setEditing(index) }}><Pencil />{t("toolbox.edit")}</Button>
            <Button variant="ghost" size="icon" aria-label={`${t("toolbox.remove")}: ${query.name}`} onClick={() => setQueries(current => current.filter((_, i) => i !== index))}><Trash2 /></Button>
          </div>)}
          {catalog.relations.length ? <Button variant="outline" disabled={queries.length >= 32} onClick={() => setEditing(queries.length)}><Plus />{t("toolbox.newQuery")}</Button>
            : <p role="status">{t("toolbox.noTables")}</p>}
        </>}
        {saved.source && <p className="ns-field-hint">{t("toolbox.republish")}</p>}
      </SourceBody>
      <div className="ns-dialog-actions">
        <Button disabled={busy || !canPublish} onClick={publish}>{t("toolbox.publish")}</Button>
      </div>
    </>}
  </fieldset>
}
