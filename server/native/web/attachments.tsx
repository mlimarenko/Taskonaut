import React, { useEffect, useRef, useState } from "react"
import { FileText, LoaderCircle, Paperclip, Upload, X } from "lucide-react"
import { Button } from "@piping-space/ui"
import { uploadFile as sendUpload } from "./generated/api"
import { isFileDrag, isInlineImage, receiveFileDrop } from "./attachment-files"
import { AttachmentUploads, type DraftFile, type UploadedFile } from "./attachment-uploads"
import { useI18n, formatNumber, localizedError } from "./i18n"
import "./attachments.css"

export type { UploadedFile } from "./attachment-uploads"

async function uploadFile(file: File, signal: AbortSignal): Promise<UploadedFile> {
  const { data } = await sendUpload({
    query: { name: file.name || "clipboard.png" }, body: file, signal,
    headers: { "Content-Type": file.type || "application/octet-stream" },
  })
  return data
}

export function useAttachments(onError: (message: unknown) => void) {
  const [files, setFiles] = useState<DraftFile[]>([])
  const queue = useRef<AttachmentUploads | null>(null)
  if (!queue.current) queue.current = new AttachmentUploads(setFiles, uploadFile)
  useEffect(() => {
    queue.current!.activate()
    return () => queue.current!.dispose()
  }, [])

  async function add(files: File[]) {
    try { await queue.current!.add(files) } catch (error) { onError(error) }
  }

  function paste(event: React.ClipboardEvent<HTMLElement>) {
    const files = Array.from(event.clipboardData.items)
      .filter(item => item.kind === "file" && item.type.startsWith("image/"))
      .map(item => item.getAsFile()).filter((file): file is File => file !== null)
    if (files.length) { event.preventDefault(); void add(files) }
  }

  return { files, uploading: files.some(file => file.uploadState === "uploading"),
    hasErrors: files.some(file => file.uploadState === "failed"),
    readyFiles: files.filter(file => file.uploadState === "ready").map(({ id, name, media_type, size }) => ({ id, name, media_type, size })),
    add, paste, clear: () => queue.current!.clear(),
    remove: (id: string) => queue.current!.remove(id), retry: (id: string) => queue.current!.retry(id) }
}

export function AttachmentPreviews({ files, remove, retry, draft = false }: { files: DraftFile[]; remove?: (id: string) => void; retry?: (id: string) => void; draft?: boolean }) {
  const { t } = useI18n()
  if (!files.length) return null
  return <div className="image-previews" aria-label={t('chat.attachedFiles')}>{files.map(file => <div className={`image-preview${isInlineImage(file.media_type) ? "" : " file-preview"}${file.uploadState === "failed" ? " upload-failed" : ""}`} key={file.localId ?? file.id} aria-busy={file.uploadState === "uploading"}>
    {draft ? <div>{preview(file)}</div> : <a href={`/api/uploads/${file.id}`}>{preview(file)}</a>}
    {file.uploadState === "uploading" && <span className="attachment-upload-status" role="status"><LoaderCircle size={13} className="upload-spinner" />{t('chat.uploading')}</span>}
    {file.uploadState === "failed" && <div className="attachment-upload-error"><span role="alert">{file.error != null ? localizedError(file.error) : t('chat.uploadFailed')}</span>{retry && <Button type="button" variant="ghost" size="sm" aria-label={t('chat.retryFile', { name: file.name })} onClick={() => retry(file.id)}>{t('chat.retry')}</Button>}</div>}
    {remove && <Button type="button" size="icon-sm" variant="secondary" aria-label={t('chat.removeFile', { name: file.name })} onClick={() => remove(file.id)}><X size={13} /></Button>}
  </div>)}</div>
}

function preview(file: DraftFile) {
  return <>{isInlineImage(file.media_type) ? <img src={file.previewUrl || `/api/uploads/${file.id}`} alt={file.name} /> : <FileText size={28} aria-hidden="true" />}
    <span title={file.name}>{file.name}</span>
    {!isInlineImage(file.media_type) && <small>{file.size < 1024 ? `${formatNumber(file.size)} B` : `${formatNumber(file.size / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} KB`}</small>}
  </>
}

export function useFileDrop(add: (files: File[]) => Promise<void>, onError: (message: unknown) => void, disabled = false) {
  const [dragging, setDragging] = useState(false)
  const depth = useRef(0)
  const reset = () => { depth.current = 0; setDragging(false) }
  useEffect(() => {
    // Dropping outside a composer must not navigate away from an unsent draft.
    const preventNavigation = (event: DragEvent) => { if (event.dataTransfer && isFileDrag(event.dataTransfer)) event.preventDefault() }
    const finish = (event: DragEvent) => { preventNavigation(event); reset() }
    window.addEventListener("dragover", preventNavigation)
    window.addEventListener("drop", finish)
    window.addEventListener("dragend", reset)
    window.addEventListener("blur", reset)
    return () => {
      window.removeEventListener("dragover", preventNavigation)
      window.removeEventListener("drop", finish)
      window.removeEventListener("dragend", reset)
      window.removeEventListener("blur", reset)
    }
  }, [])
  useEffect(() => { if (disabled) reset() }, [disabled])
  return { dragging, handlers: {
    onDragEnter(event: React.DragEvent<HTMLElement>) {
      if (!isFileDrag(event.dataTransfer)) return
      event.preventDefault(); event.stopPropagation()
      depth.current += 1
      if (!disabled) setDragging(true)
    },
    onDragOver(event: React.DragEvent<HTMLElement>) {
      if (!isFileDrag(event.dataTransfer)) return
      event.preventDefault(); event.stopPropagation()
      event.dataTransfer.dropEffect = disabled ? "none" : "copy"
    },
    onDragLeave(event: React.DragEvent<HTMLElement>) {
      if (!isFileDrag(event.dataTransfer)) return
      event.preventDefault(); event.stopPropagation()
      depth.current = Math.max(0, depth.current - 1)
      if (!depth.current) setDragging(false)
    },
    onDrop(event: React.DragEvent<HTMLElement>) {
      if (receiveFileDrop(event, add, onError, disabled)) reset()
    },
  } }
}

export function FileDropOverlay() {
  const { t } = useI18n()
  return <div className="file-drop-overlay" role="status"><Upload size={28} /><strong>{t('chat.dropFiles')}</strong><span>{t('chat.dropLimit')}</span></div>
}

export function AttachButton({ add, disabled, compact = false }: { add: (files: File[]) => Promise<void>; disabled?: boolean; compact?: boolean }) {
  const { t } = useI18n()
  const input = useRef<HTMLInputElement>(null)
  return <>
    {/* One visible focus stop: the button owns the accessible name, and the unrendered input still opens the native picker. */}
    <input ref={input} hidden type="file" multiple disabled={disabled} onChange={event => { void add(Array.from(event.target.files ?? [])); event.target.value = "" }} />
    <Button type="button" variant="ghost" size={compact ? "icon-sm" : "sm"} aria-label={t('chat.attach')} title={t('chat.attachFiles')} disabled={disabled} onClick={() => input.current?.click()}><Paperclip size={16} />{!compact && <span className="composer-optional-label">{t('chat.attach')}</span>}</Button>
  </>
}
