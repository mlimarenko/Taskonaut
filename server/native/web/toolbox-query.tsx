import { useLayoutEffect, useRef, useState } from "react"
import { Plus, Trash2 } from "lucide-react"
import { Button, Checkbox } from "@/components/ui"
import { TextField } from "@/components/ui/field"
import { Notice } from "@/components/ui/alert"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow } from "@/components/ui/table"
import type { Query, Relation, ToolboxPreview } from "./generated/api"
import { useI18n } from "./i18n"
import { Choice } from "./settings-choice"

function Feedback({ children }: { children: React.ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => { ref.current?.scrollIntoView({ block: "nearest" }) }, [])
  return <div ref={ref}>{children}</div>
}

export function SourceBody({ children, error }: { children: React.ReactNode; error: string }) {
  return <div className="ns-source-body">
    {children}
    {error && <Feedback key={error}><Notice error>{error}</Notice></Feedback>}
  </div>
}

export function Results({ rows }: ToolboxPreview) {
  const { t } = useI18n()
  if (!rows.length) return <Feedback><p role="status">{t("toolbox.noRows")}</p></Feedback>
  const keys = [...new Set(rows.flatMap(row => Object.keys(row)))]
  return <Feedback><TableRegion aria-label={t("toolbox.previewResults")} className="ns-source-preview">
    <Table>
      <TableHeader><TableRow>{keys.map(key => <TableHead key={key}>{key}</TableHead>)}</TableRow></TableHeader>
      <TableBody>{rows.map((row, i) => <TableRow key={i}>
        {keys.map(key => <TableCell key={key}>{typeof row[key] === "string" ? row[key] : JSON.stringify(row[key])}</TableCell>)}
      </TableRow>)}</TableBody>
    </Table>
  </TableRegion></Feedback>
}

type Parameter = NonNullable<Query["parameters"]>[number]
const types = ["string", "integer", "boolean", "float"] as const
const identifier = (value: string) => /^[a-z][a-z0-9_]{0,62}$/.test(value)
const option = (value: string) => ({ value, label: value })

function testArguments(params: Parameter[], values: string[]) {
  const result: Record<string, unknown> = {}
  for (const [i, p] of params.entries()) {
    const text = values[i] ?? ""
    if (p.type === "boolean") {
      if (text !== "true" && text !== "false") return null
      result[p.name] = text === "true"
    } else if (p.type === "string") result[p.name] = text
    else {
      const number = Number(text)
      if (!text.trim() || !Number.isFinite(number) || p.type === "integer" && !Number.isSafeInteger(number)) return null
      result[p.name] = number
    }
  }
  return result
}

export function QueryEditor({ query, relations, names, busy, onCancel, onChange, onSave, onTest, rows, header, requestError }: {
  header: React.ReactNode; requestError: string
  query?: Query; relations: Relation[]; names: string[]; busy: boolean
  onCancel: () => void; onChange: () => void; onSave: (draft: Query) => void
  onTest: (draft: Query, args: Record<string, unknown>) => void; rows?: ToolboxPreview["rows"]
}) {
  const { t } = useI18n()
  const [draft, setDraft] = useState<Query>(query ?? { name: "", description: "", schema_name: "", table: "", columns: [], parameters: [] })
  const [values, setValues] = useState<string[]>([])
  const [error, setError] = useState<"toolbox.queryInvalid" | "toolbox.testInvalid">()
  const relation = relations.find(r => r.schema_name === draft.schema_name && r.table === draft.table)
  const params = draft.parameters ?? []
  const patch = (change: Partial<Query>) => {
    onChange()
    setError(undefined)
    setDraft(current => ({ ...current, ...change }))
  }
  const parameter = (index: number, change: Partial<Parameter>) =>
    patch({ parameters: params.map((p, i) => index === i ? { ...p, ...change } : p) })
  const submit = (test: boolean) => {
    if (!relation || !identifier(draft.name) || names.includes(draft.name) || !draft.description.trim()
      || !draft.columns.length || draft.columns.some(c => !relation.columns.includes(c))
      || params.some(p => !identifier(p.name) || !relation.columns.includes(p.column))
      || new Set(params.map(p => p.name)).size !== params.length || new Set(params.map(p => p.column)).size !== params.length) {
      setError("toolbox.queryInvalid")
      return
    }
    if (!test) return onSave(draft)
    const args = testArguments(params, values)
    if (!args) return setError("toolbox.testInvalid")
    setError(undefined)
    onTest(draft, args)
  }
  const unused = relation?.columns.find(column => !params.some(p => p.column === column))
  return <>
    <SourceBody error={error ? t(error) : requestError}>
      {header}
      <div className="ns-source-fields">
        <TextField required label={t("toolbox.queryName")} maxLength={63} placeholder="order_status" value={draft.name} onChange={event => patch({ name: event.target.value })} />
        <div className="ns-field">
          <label>{t("toolbox.table")}</label>
          <Choice label={t("toolbox.table")} disabled={busy} value={relation ? `${relation.schema_name}.${relation.table}` : ""}
            options={relations.map(r => option(`${r.schema_name}.${r.table}`))} onChange={value => {
              const found = relations.find(r => `${r.schema_name}.${r.table}` === value)
              if (found) {
                setValues([])
                patch({ schema_name: found.schema_name, table: found.table, columns: [], parameters: [] })
              }
            }} />
        </div>
      </div>
      <TextField required label={t("toolbox.description")} maxLength={512} value={draft.description} onChange={event => patch({ description: event.target.value })} />
      {relation && <fieldset className="ns-kind-options">
        <legend>{t("toolbox.columns")}</legend>
        <div className="ns-kind-grid">{relation.columns.map(column => <label className="check-label" key={column}>
          <Checkbox checked={draft.columns.includes(column)} disabled={busy || draft.columns.length >= 32 && !draft.columns.includes(column)}
            onChange={event => patch({ columns: event.target.checked ? [...draft.columns, column] : draft.columns.filter(item => item !== column) })} />
          {column}
        </label>)}</div>
      </fieldset>}
      {relation && params.map((p, index) => <fieldset className="ns-kind-options" key={index}>
        <legend>{t("toolbox.parameters")} {index + 1}</legend>
        <div className="ns-source-parameter">
          <TextField label={t("toolbox.parameterName")} maxLength={63} required value={p.name} onChange={event => parameter(index, { name: event.target.value })} />
          <div className="ns-field"><label>{t("toolbox.parameterColumn")}</label>
            <Choice label={t("toolbox.parameterColumn")} disabled={busy} value={p.column} options={relation.columns.map(option)} onChange={column => parameter(index, { column })} />
          </div>
          <div className="ns-field"><label>{t("toolbox.parameterType")}</label>
            <Choice label={t("toolbox.parameterType")} disabled={busy} value={p.type} options={types.map(option)} onChange={value => {
              const type = types.find(item => item === value)
              if (type) parameter(index, { type })
            }} />
          </div>
          <TextField label={t("toolbox.testValue")} autoComplete="off" value={values[index] ?? ""} onChange={event => {
            const next = [...values]; next[index] = event.target.value; setValues(next); patch({})
          }} />
          <Button size="icon" variant="ghost" aria-label={`${t("toolbox.removeParameter")} ${index + 1}`} onClick={() => {
            patch({ parameters: params.filter((_, i) => index !== i) })
            setValues(values.filter((_, i) => index !== i))
          }}><Trash2 /></Button>
        </div>
      </fieldset>)}
      {unused && params.length < 12 && <Button variant="outline" onClick={() => patch({
        parameters: [...params, { name: identifier(unused) ? unused : "", column: unused, type: "string" }],
      })}><Plus />{t("toolbox.addParameter")}</Button>}
      {rows && <Results rows={rows} />}
    </SourceBody>
    <div className="ns-dialog-actions">
      <Button variant="ghost" onClick={onCancel}>{t("toolbox.discardQuery")}</Button>
      <Button variant="outline" onClick={() => submit(true)}>{t("toolbox.preview")}</Button>
      <Button onClick={() => submit(false)}>{t("toolbox.saveQuery")}</Button>
    </div>
  </>
}
