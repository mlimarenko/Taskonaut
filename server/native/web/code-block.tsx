import React, { useEffect, useMemo, useRef, useState } from "react"
import parse from "html-react-parser"
import hljs from "highlight.js/lib/core"
import javascript from "highlight.js/lib/languages/javascript"
import typescript from "highlight.js/lib/languages/typescript"
import python from "highlight.js/lib/languages/python"
import bash from "highlight.js/lib/languages/bash"
import json from "highlight.js/lib/languages/json"
import css from "highlight.js/lib/languages/css"
import xml from "highlight.js/lib/languages/xml"
import { Check, ChevronRight, Copy } from "lucide-react"
import { Card } from "@/components/ui/card"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { closeLayerOnEscape } from "./disclosure"
import { useI18n } from "./i18n"
import { UtilityAction } from "./utility-action"
import "./code-block.css"

for (const [name, language] of Object.entries({ javascript, typescript, python, bash, json, css, xml })) hljs.registerLanguage(name, language)

const highlightLimit = 50_000

export function DiffView({ text, label }: { text: string; label: string }) {
  const lines = useMemo(() => {
    if (text.length > highlightLimit) return text
    let inHunk = false
    return text.split(/(?<=\n)/).map((line, index) => {
      if (line.startsWith("diff ")) inHunk = false
      if (line.startsWith("@@")) inHunk = true
      const fileHeader = !inHunk && /^(---|\+\+\+)\s/.test(line)
      const kind = fileHeader || line.startsWith("@@") ? "context"
        : line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : undefined
      return <span key={index} data-change={kind}>{line}</span>
    })
  }, [text])
  return <pre className="code-source code-diff" tabIndex={0} aria-label={label}><code>{lines}</code></pre>
}

function SourceView({ text, language, label }: { text: string; language?: string; label: string }) {
  const highlighted = useMemo(() => {
    if (text.length > highlightLimit || !language || !hljs.getLanguage(language)) return text
    // Highlight.js escapes source text; only its generated token spans are parsed.
    return parse(hljs.highlight(text, { language, ignoreIllegals: true }).value)
  }, [text, language])
  const numbers = useMemo(() => {
    const count = text.split("\n").length - Number(text.endsWith("\n"))
    return Array.from({ length: count }, (_, index) => index + 1).join("\n")
  }, [text])
  return <pre className="code-source" tabIndex={0} aria-label={label}>
    <span className="code-line-numbers" aria-hidden="true">{numbers}</span>
    <code>{highlighted}</code>
  </pre>
}

export function CodeBlock({ children }: { children?: React.ReactNode }) {
  const code = React.Children.toArray(children)[0]
  const props = React.isValidElement<{ className?: string; children?: React.ReactNode }>(code) ? code.props : undefined
  if (!props || typeof props.children !== "string") return <pre>{children}</pre>
  const language = /(?:^|\s)language-([^\s]+)/.exec(props.className ?? "")?.[1]
  return <CodeDisclosure text={props.children} language={language} />
}

function CodeDisclosure({ text, language }: { text: string; language?: string }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(true)
  const trigger = useRef<HTMLButtonElement>(null)
  const [feedback, setFeedback] = useState<{ text: string; copied: boolean }>()
  const result = feedback?.text === text ? feedback.copied : undefined
  const name = language ?? t("chat.plainText")
  const label = t("chat.code", { language: name })
  useEffect(() => {
    if (!feedback?.copied) return
    const timeout = setTimeout(() => setFeedback(undefined), 2000)
    return () => clearTimeout(timeout)
  }, [feedback])
  async function copy() {
    try { await navigator.clipboard.writeText(text); setFeedback({ text, copied: true }) }
    catch { setFeedback({ text, copied: false }) }
  }
  return <Card asChild inset><Collapsible className="code-block" open={open} onOpenChange={setOpen}
    onKeyDown={event => {
      if (open) closeLayerOnEscape(event, () => { setOpen(false); trigger.current?.focus() })
    }}>
    <div className="code-block-header">
      <CollapsibleTrigger ref={trigger} className="code-toggle" aria-label={t("chat.codeBlock", { language: name })}>
        <ChevronRight size={14} aria-hidden="true" /><span>{name}</span>
      </CollapsibleTrigger>
      <UtilityAction type="button" label={result ? t("chat.codeCopied") : t("chat.copyCode")} onClick={copy}>
        {result ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
      </UtilityAction>
    </div>
    <CollapsibleContent forceMount hidden={!open}>
      {/^(diff|patch)$/i.test(language ?? "") ? <DiffView text={text} label={label} />
        : <SourceView text={text} language={language} label={label} />}
    </CollapsibleContent>
    <span role="status" className={result === false ? "code-copy-error" : "visually-hidden"}>
      {result === false ? t("chat.copyFailed") : result ? t("chat.codeCopied") : null}
    </span>
  </Collapsible></Card>
}
