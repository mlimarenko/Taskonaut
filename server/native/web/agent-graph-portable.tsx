import { FilePicker } from "./file-picker"
import React, { useId, useState } from "react"
import { Button, Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@piping-space/ui"
import { getAgentGraphDraft, importAgentGraph, type GraphDraft } from "./generated/api"
import { ApiError } from "./api"
import { InterfaceError, useI18n } from "./i18n"
import { parsePortableDocument, portableImportBody } from "./agent-graph-editor-state"
import { useMutation } from "./settings-state"
import { WorkflowErrors } from "./workflow-errors"

export function GraphImportDialog({ drafts, onImported, trigger }: { drafts: GraphDraft[]; onImported: (draft: GraphDraft) => void; trigger?: React.ReactNode }) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [file, setFile] = useState<{ raw: string; graphId: string; name: string; expected: number; stale?: boolean } | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [reading, setReading] = useState(false)
  const mutation = useMutation()
  const busy = mutation.busy || reading
  const conflict = mutation.reason instanceof ApiError && mutation.reason.status === 409
  const needsRefresh = file?.stale || conflict
  const dismiss = () => { setOpen(false); setFile(null); setError(null); mutation.reset() }
  const submit = () => {
    if (!file) return
    if (needsRefresh) {
      setFile({ ...file, stale: true })
      let latest: GraphDraft
      void mutation.run(async () => {
        latest = (await getAgentGraphDraft({ path: { graph_id: file.graphId } })).data
      }, () => setFile({ ...file, name: latest.definition.name, expected: latest.version, stale: false }))
      return
    }
    let result: GraphDraft
    void mutation.run(async () => {
      result = (await importAgentGraph({ body: { document: parsePortableDocument(file.raw), expected_version: file.expected },
        bodySerializer: () => portableImportBody(file.raw, file.expected) })).data
    }, () => { dismiss(); onImported(result) })
  }
  return <Dialog open={open} onOpenChange={next => { if (busy) return; if (next) setOpen(true); else dismiss() }}>
    <DialogTrigger asChild>{trigger ?? <Button variant="outline">{t("editor.import")}</Button>}</DialogTrigger>
    <DialogContent className="native-settings-dialog agent-graph-import" data-slot="dialog-content"
      aria-describedby={undefined} aria-busy={busy} closeLabel={t("common.close")}>
      <DialogHeader data-slot="dialog-header"><DialogTitle>{t("editor.import")}</DialogTitle></DialogHeader>
      <div className="ns-field">
        <FilePicker id={id} label={t("editor.portableFile")} accept=".json,application/json" disabled={busy} onChange={event => {
          const selected = event.target.files?.[0]
          if (!selected) return
          setFile(null); setError(null); mutation.reset()
          if (selected.size > 4_000_000) { setError(new InterfaceError("editor.fileTooLarge")); return }
          setReading(true)
          void selected.arrayBuffer().then(bytes => {
            const raw = new TextDecoder("utf-8", { fatal: true }).decode(bytes)
            const document = parsePortableDocument(raw)
            const graphId = document.definition.id
            if (typeof graphId !== "string" || !graphId) throw new InterfaceError("editor.invalidFile")
            const draft = drafts.find(item => item.definition.id === graphId)
            const name = typeof document.definition.name === "string" ? document.definition.name.trim() : ""
            setFile({ raw, graphId, name: draft?.definition.name ?? (name || graphId), expected: draft?.version ?? 0 })
          }).catch(reason => setError(reason instanceof InterfaceError ? reason : new InterfaceError("editor.invalidFile"))).finally(() => setReading(false))
        }} />
        {file && <p className="agent-graph-identifier" title={file.graphId} role="status">{file.name}</p>}
        <WorkflowErrors error={error || (conflict ? new InterfaceError("editor.importConflict") : mutation.reason)} />
      </div>
      <DialogFooter>
        <Button variant="outline" disabled={busy} onClick={dismiss}>{t("editor.cancel")}</Button>
        <Button disabled={!file || busy} onClick={submit}>
          {t(needsRefresh ? "editor.importLatest" : file?.expected ? "editor.importReplace" : "editor.importDraft")}
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
}
