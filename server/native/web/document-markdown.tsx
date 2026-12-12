import { createContext, useContext } from "react"
import Markdown, { type Components } from "react-markdown"
import remarkGfm from "remark-gfm"
import { CodeBlock } from "./code-block"
import { externalUrl, fileReference, previewFileLink, type OpenFile } from "./file-links"
import { useI18n } from "./i18n"
import "./document-markdown.css"

type Scope = "history" | { sessionId: string; onOpenFile?: OpenFile }
const DocumentScope = createContext<Scope>("history")

// React Markdown mounts these as components. Keep their identity across background reads.
const documentComponents: Components = {
  pre: CodeBlock,
  a: function DocumentLink({ href, children }) {
    const scope = useContext(DocumentScope)
    const local = href && (scope === "history"
      ? /^\/#run=[a-f0-9]{32}$/.test(href) || /^\/api\/runs\/[a-f0-9]{32}\/artifact(?:\?revision=[a-f0-9]{24,64})?$/.test(href)
      : scope.onOpenFile && fileReference(href, scope.sessionId, location.origin))
    if (local) return <a key={href} href={href}>{children}</a>
    const url = externalUrl(href)
    return url ? <a key={url} href={url} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span>
  },
  img: function DocumentImage({ alt }) {
    const { t } = useI18n()
    return <span className="document-image-note">{t("workspace.markdownImage", { alt: alt || t("workspace.notEmbedded") })}</span>
  },
  table: function DocumentTable({ children }) {
    const { t } = useI18n()
    const history = useContext(DocumentScope) === "history"
    return <div className="document-table" role="region" aria-label={t(history ? "workspace.historyMessageTable" : "workspace.documentTable")} tabIndex={0}><table>{children}</table></div>
  },
}

export function DocumentMarkdown({ scope, text }: { scope: Scope; text: string }) {
  return <div key={scope === "history" ? scope : scope.sessionId} className="document-markdown"
    onClickCapture={scope === "history" ? undefined : event => previewFileLink(event, scope.sessionId, scope.onOpenFile)}>
    <DocumentScope.Provider value={scope}>
      <Markdown skipHtml remarkPlugins={[remarkGfm]} components={documentComponents}>{text}</Markdown>
    </DocumentScope.Provider>
  </div>
}
