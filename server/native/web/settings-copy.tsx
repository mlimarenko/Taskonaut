import { useEffect, useId, useRef, useState } from "react"
import { Button, Input } from "@/components/ui"
import { Check, Copy } from "lucide-react"
import { useI18n } from "./i18n"

type CopyProps = { value: string; label: string; copiedLabel: string }

export function CopyValueButton({ value, label, copiedLabel }: CopyProps) {
  const { t } = useI18n()
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle")
  useEffect(() => {
    if (state !== "copied") return
    const timer = window.setTimeout(() => setState("idle"), 2000)
    return () => window.clearTimeout(timer)
  }, [state])
  return <>
    <Button type="button" variant="outline" onClick={async () => {
      try {
        await navigator.clipboard.writeText(value)
        setState("copied")
      } catch { setState("failed") }
    }}>{state === "copied" ? <Check size={16} aria-hidden="true" /> : <Copy size={16} aria-hidden="true" />}{label}</Button>
    <span className="ns-field-hint" role="status">{state === "copied" ? copiedLabel : state === "failed" ? t("settings.copyFailed") : ""}</span>
  </>
}

export function IssuedSecret({ fieldLabel, hint, ...copy }: CopyProps & { fieldLabel: string; hint?: string }) {
  const { t } = useI18n()
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  const [visible, setVisible] = useState(false)
  useEffect(() => {
    if (visible) { input.current?.focus(); input.current?.select() }
  }, [visible])
  return <div className="ns-field">
    <label htmlFor={id}>{fieldLabel}</label>
    <Input ref={input} id={id} readOnly type={visible ? "text" : "password"} autoComplete="off" spellCheck={false}
      value={copy.value} aria-describedby={hint ? `${id}-hint` : undefined} onFocus={event => event.currentTarget.select()} />
    {hint && <p className="ns-field-hint" id={`${id}-hint`}>{hint}</p>}
    <div className="ns-copy-actions">
      <Button type="button" variant="outline" aria-controls={id} onClick={() => setVisible(!visible)}>
        {t(visible ? "settings.hideValue" : "settings.showValue")}
      </Button>
      <CopyValueButton {...copy} />
    </div>
  </div>
}
