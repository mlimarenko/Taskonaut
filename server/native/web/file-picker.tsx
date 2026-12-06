import React, { forwardRef, useId, useImperativeHandle, useRef, useState } from "react"
import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"
import "./file-picker.css"

export type FilePickerHandle = { input: HTMLInputElement | null; clear: () => void }

export const FilePicker = forwardRef<FilePickerHandle, Omit<React.InputHTMLAttributes<HTMLInputElement>, "type" | "multiple"> & { label: string }>(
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
      <Button asChild variant="outline"><span className="file-picker-target">
        <span id={action}>{t("common.chooseFile")}</span>
        <input {...props} ref={input} type="file" aria-labelledby={`${action} ${fieldLabel}`} aria-describedby={[description, describedBy].filter(Boolean).join(" ")} onChange={event => {
          setFilename(event.currentTarget.files?.[0]?.name ?? "")
          onChange?.(event)
        }} />
      </span></Button>
      <span id={description} className="file-picker-name" title={filename || undefined} aria-live="polite">{filename || t("common.noFile")}</span>
      </div>
    </>
  },
)
