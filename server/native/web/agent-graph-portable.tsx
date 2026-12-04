import React, { useId, useState } from "react"
import { Label } from "@/components/ui/label"
import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger, Input } from "@piping-space/ui"
import { getAgentGraphDraft, importAgentGraph, type GraphDraft } from "./generated/api"
import { ApiError } from "./api"
import { InterfaceError, useI18n } from "./i18n"
import { parsePortableDocument, portableImportBody } from "./agent-graph-editor-state"
import { useMutation } from "./settings-state"
import { WorkflowErrors } from "./workflow-errors"

export function GraphImportDialog({ drafts, onImported }: { drafts: GraphDraft[]; onImported: (draft: GraphDraft) => void }) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [file, setFile] = useState<{ name: string; raw: string; graphId: string; digest: string; expected: number } | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [reading, setReading] = useState(false)
  const mutation = useMutation()
  const busy = mutation.busy || reading
  return <Dialog open={open} onOpenChange={next => { if (!busy) setOpen(next) }}>
    <DialogTrigger asChild><Button variant="outline">{t("editor.import")}</Button></DialogTrigger>
    <DialogContent className="native-settings-dialog agent-graph-import" data-slot="dialog-content" closeLabel={t("common.close")}>
      <DialogHeader data-slot="dialog-header"><DialogTitle>{t("editor.import")}</DialogTitle><DialogDescription data-slot="dialog-description">{t("editor.importHelp")}</DialogDescription></DialogHeader>
      <div className="ns-field"><Label htmlFor={id}>{t("editor.portableFile")}</Label><Input id={id} type="file" accept=".json,application/json" disabled={busy} onChange={event => {
        const selected = event.target.files?.[0]
        setFile(null); setError(null)
        if (!selected) return
        if (selected.size > 4_000_000) { setError(new InterfaceError("editor.fileTooLarge")); return }
        setReading(true)
        void selected.arrayBuffer().then(bytes => {
          const raw = new TextDecoder("utf-8", { fatal: true }).decode(bytes)
          const document = parsePortableDocument(raw)
          const graphId = document.definition.id
          if (typeof graphId !== "string") throw new InterfaceError("editor.invalidFile")
          setFile({ name: selected.name, raw, graphId, digest: document.digest, expected: drafts.find(item => item.definition.id === graphId)?.version ?? 0 })
        }).catch(reason => setError(reason instanceof InterfaceError ? reason : new InterfaceError("editor.invalidFile"))).finally(() => setReading(false))
      }} /></div>
      {file && <div className="ns-field"><p>{file.name} · <code>{file.graphId}</code></p><p className="break-all">{file.digest}</p>
        <p>{file.expected ? t("editor.importReplace", { version: file.expected }) : t("editor.importNew")}</p>
      </div>}
      <WorkflowErrors error={error || mutation.reason} />
      {file && mutation.reason instanceof ApiError && mutation.reason.status === 409 && <Button variant="outline" disabled={busy} onClick={() => {
        let latest: GraphDraft
        void mutation.run(async () => { latest = (await getAgentGraphDraft({ path: { graph_id: file.graphId } })).data }, () => setFile({ ...file, expected: latest.version }))
      }}>{t("editor.importLatest")}</Button>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={() => setOpen(false)}>{t("editor.cancel")}</Button>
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
