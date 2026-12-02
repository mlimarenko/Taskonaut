import React, { createContext, useContext, useState } from "react"
import { ExternalLink, ImageOff, Maximize2 } from "lucide-react"
import { Button, Dialog, DialogContent, DialogTitle, DialogTrigger } from "@piping-space/ui"
import { useI18n } from "./i18n"
import "./message-image.css"

const InsideLink = createContext(false)

/** A linked Markdown image keeps its destination, without a nested button. */
export function MessageImageLink(props: React.ComponentProps<"a">) {
  return <InsideLink.Provider value><a {...props} /></InsideLink.Provider>
}

export function MessageImage({ src, alt, title }: { src?: string; alt?: string; title?: string }) {
  const { t } = useI18n()
  const linked = useContext(InsideLink)
  const [failed, setFailed] = useState(false)
  const [dialogFailed, setDialogFailed] = useState(false)
  const label = alt || t('chat.image')
  // A preview that already failed keeps one direct path to the source instead
  // of a dialog that can only repeat the same placeholder.
  const unavailable = (recover: boolean) => <span className="message-image-unavailable"><ImageOff size={20} aria-hidden="true" />
    <span>{label}<small>{t('chat.imageUnavailable')}</small></span>
    {recover && src && <a className="message-image-unavailable-link" href={src} target="_blank" rel="noreferrer"><span>{t('chat.openOriginal')}</span><ExternalLink size={14} aria-hidden="true" /></a>}
  </span>
  const preview = failed || !src ? unavailable(!linked && Boolean(src)) : <img className="message-image-preview" src={src}
    alt={alt || t('chat.image')} title={title} decoding="async" onError={() => setFailed(true)} />

  if (linked || !src || failed) return preview
  return <Dialog onOpenChange={open => { if (open) setDialogFailed(false) }}>
    <DialogTrigger asChild>
      <Button type="button" variant="ghost" className="message-image" aria-label={t('chat.enlargeImage', { name: label })}>
        {preview}
        <span className="message-image-expand" aria-hidden="true"><Maximize2 size={14} /></span>
      </Button>
    </DialogTrigger>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="message-image-dialog" aria-describedby={undefined}>
      <div className="message-image-toolbar">
        <DialogTitle className="message-image-title" title={label}>{label}</DialogTitle>
        <Button asChild variant="ghost" className="message-image-original">
          <a href={src} target="_blank" rel="noreferrer" aria-label={t('chat.openOriginal')}><ExternalLink size={16} aria-hidden="true" /><span>{t('chat.openOriginal')}</span></a>
        </Button>
      </div>
      <div className="message-image-stage">
        {dialogFailed ? unavailable(false) : <img src={src} alt={alt || t('chat.image')} onError={() => setDialogFailed(true)} />}
      </div>
    </DialogContent>
  </Dialog>
}
