import { FilePicker } from "./file-picker"
import React, { useId, useState } from "react"
import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@piping-space/ui"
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
  const [file, setFile] = useState<{ raw: string; graphId: string; digest: string; expected: number } | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [reading, setReading] = useState(false)
  const mutation = useMutation()
  const busy = mutation.busy || reading
  const dismiss = () => { setOpen(false); setFile(null); setError(null); mutation.reset() }
  return <Dialog open={open} onOpenChange={next => { if (busy) return; if (next) setOpen(true); else dismiss() }}>
    <DialogTrigger asChild>{trigger ?? <Button variant="outline">{t("editor.import")}</Button>}</DialogTrigger>
    <DialogContent className="native-settings-dialog agent-graph-import" data-slot="dialog-content" closeLabel={t("common.close")}>
      <DialogHeader data-slot="dialog-header"><DialogTitle>{t("editor.import")}</DialogTitle><DialogDescription data-slot="dialog-description">{t("editor.importHelp")}</DialogDescription></DialogHeader>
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
            if (typeof graphId !== "string") throw new InterfaceError("editor.invalidFile")
            setFile({ raw, graphId, digest: document.digest, expected: drafts.find(item => item.definition.id === graphId)?.version ?? 0 })
          }).catch(reason => setError(reason instanceof InterfaceError ? reason : new InterfaceError("editor.invalidFile"))).finally(() => setReading(false))
        }} />
      </div>
      {file && <div className="ns-field"><p className="agent-graph-identifier"><code>{file.graphId}</code></p><p className="break-all">{file.digest}</p>
        <p>{file.expected ? t("editor.importReplace", { version: file.expected }) : t("editor.importNew")}</p>
      </div>}
      <WorkflowErrors error={error || mutation.reason} />
      {file && mutation.reason instanceof ApiError && mutation.reason.status === 409 && <Button variant="outline" disabled={busy} onClick={() => {
        let latest: GraphDraft
        void mutation.run(async () => { latest = (await getAgentGraphDraft({ path: { graph_id: file.graphId } })).data }, () => setFile({ ...file, expected: latest.version }))
      }}>{t("editor.importLatest")}</Button>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={dismiss}>{t("editor.cancel")}</Button>
        <Button disabled={!file || busy} onClick={() => {
          if (!file) return
          let result: GraphDraft
          void mutation.run(async () => {
            result = (await importAgentGraph({ body: { document: parsePortableDocument(file.raw), expected_version: file.expected },
              bodySerializer: () => portableImportBody(file.raw, file.expected) })).data
          }, () => { setOpen(false); setFile(null); onImported(result) })
        }}>{t("editor.importDraft")}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}
