import React, { forwardRef, useId, useImperativeHandle, useRef, useState } from "react"
import { Button } from "@/components/ui"
import { useI18n } from "./i18n"
import "./file-picker.css"

export type FilePickerHandle = { input: HTMLInputElement | null; clear: () => void }
type FileInputProps = Omit<React.InputHTMLAttributes<HTMLInputElement>, "type" | "multiple">

export const FilePickerButton = forwardRef<HTMLInputElement, FileInputProps & {
  caption: string; captionId?: string; variant?: "outline" | "ghost"
}>(function FilePickerButton({ caption, captionId, variant = "outline", ...props }, ref) {
  return <Button asChild variant={variant}><span className="file-picker-target">
    <span id={captionId}>{caption}</span>
    <input {...props} ref={ref} type="file" />
  </span></Button>
})

export const FilePicker = forwardRef<FilePickerHandle, FileInputProps & { label: string }>(
  function FilePicker({ label, onChange, "aria-describedby": describedBy, ...props }, ref) {
    const { t } = useI18n()
    const input = useRef<HTMLInputElement>(null)
    const description = useId()
    const action = useId()
    const fieldLabel = useId()
    const [filename, setFilename] = useState("")
    useImperativeHandle(ref, () => ({
      get input() { return input.current },
      clear() { if (input.current) input.current.value = ""; setFilename("") },
    }), [])
    return <>
      <label id={fieldLabel} htmlFor={props.id}>{label}</label>
      <div className="file-picker">
      <FilePickerButton {...props} ref={input} captionId={action} caption={t("common.chooseFile")}
        aria-labelledby={`${action} ${fieldLabel}`} aria-describedby={[description, describedBy].filter(Boolean).join(" ")} onChange={event => {
          setFilename(event.currentTarget.files?.[0]?.name ?? "")
          onChange?.(event)
        }} />
      <span id={description} className="file-picker-name" title={filename || undefined} aria-live="polite">{filename || t("common.noFile")}</span>
      </div>
    </>
  },
)
