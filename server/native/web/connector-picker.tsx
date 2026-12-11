import { useId } from "react"
import { Braces, Bug, Check, ListChecks, Network, Terminal, type LucideIcon } from "lucide-react"
import githubMark from "./assets/connectors/github.svg"
import gitlabMark from "./assets/connectors/gitlab.svg"
import ironragMark from "./assets/connectors/ironrag.svg?no-inline"
import kubernetesMark from "./assets/connectors/kubernetes.svg"
import linearMark from "./assets/connectors/linear.svg"
import notionMark from "./assets/connectors/notion.svg"
import sonarqubeMark from "./assets/connectors/sonarqube.svg"
import youtrackMark from "./assets/connectors/youtrack.svg"
import slackMark from "./assets/slack-logo.svg"
import { connectionProviderLabel } from "./connection-instances"
import type { ConnectionType } from "./generated/api"

type Provider = ConnectionType["provider"]
type Mark = { image: string; monochrome?: boolean } | { Icon: LucideIcon }

const marks: Record<Provider, Mark> = {
  api: { Icon: Braces },
  github: { image: githubMark, monochrome: true },
  gitlab: { image: gitlabMark },
  glitchtip: { Icon: Bug },
  ironrag: { image: ironragMark },
  kubernetes: { image: kubernetesMark },
  linear: { image: linearMark, monochrome: true },
  notion: { image: notionMark },
  piping: { Icon: Network },
  planfix: { Icon: ListChecks },
  slack: { image: slackMark },
  sonarqube: { image: sonarqubeMark },
  ssh: { Icon: Terminal },
  youtrack: { image: youtrackMark },
}

function ConnectorMark({ provider }: { provider: Provider }) {
  const mark = marks[provider]
  if ("Icon" in mark) return <mark.Icon className="ns-connector-mark" size={24} aria-hidden="true" />
  if (mark.monochrome) return <span className="ns-connector-mark ns-connector-mark-mask" style={{ maskImage: `url("${mark.image}")` }} aria-hidden="true" />
  return <img className="ns-connector-mark" src={mark.image} width={24} height={24} alt="" />
}

export function ConnectorPicker({ label, providers, value, onChange, disabled }: {
  label: string
  providers: readonly Provider[]
  value: string
  onChange: (provider: Provider) => void
  disabled?: boolean
}) {
  const name = useId()
  return <fieldset className="ns-connector-picker" disabled={disabled}>
    <legend>{label}</legend>
    <div className="ns-connector-grid">
      {providers.map(provider => <label className="ns-connector-card" key={provider}>
        <input className="visually-hidden" type="radio" name={name} value={provider} checked={value === provider} onChange={() => onChange(provider)} />
        <ConnectorMark provider={provider} />
        <span>{connectionProviderLabel(provider)}</span>
        <span className="ns-connector-indicator" aria-hidden="true"><Check size={14} strokeWidth={2.5} /></span>
      </label>)}
    </div>
  </fieldset>
}
