import { useId } from "react"
import { Braces, Check, Database, Shield, Terminal, type LucideIcon } from "lucide-react"
import bookstackMark from "./assets/connectors/bookstack.png"
import confluenceMark from "./assets/connectors/confluence.svg"
import glitchtipMark from "./assets/connectors/glitchtip.png"
import grafanaMark from "./assets/connectors/grafana.svg"
import githubMark from "./assets/connectors/github.svg"
import gitlabMark from "./assets/connectors/gitlab.svg"
import ironragMark from "./assets/connectors/ironrag.svg?no-inline"
import kubernetesMark from "./assets/connectors/kubernetes.svg"
import linearMark from "./assets/connectors/linear.svg"
import notionMark from "./assets/connectors/notion.svg"
import sonarqubeMark from "./assets/connectors/sonarqube.svg"
import youtrackMark from "./assets/connectors/youtrack.svg"
import slackMark from "./assets/slack-logo.svg"
import pipingMark from "./assets/connectors/piping.svg"
import planfixMark from "./assets/connectors/planfix.svg"
import prometheusMark from "./assets/connectors/prometheus.svg"
import sentryMark from "./assets/connectors/sentry.svg"
import victoriametricsMark from "./assets/connectors/victoriametrics.svg"
import zabbixMark from "./assets/connectors/zabbix.png"
import { connectionProviderLabel } from "./connection-instances"
import type { ConnectionType } from "./generated/api"

type Provider = ConnectionType["provider"]
type Mark = { image: string; monochrome?: boolean } | { Icon: LucideIcon }

const marks: Record<Provider, Mark> = {
  api: { Icon: Braces },
  toolbox: { Icon: Database },
  github: { image: githubMark, monochrome: true },
  gitlab: { image: gitlabMark },
  glitchtip: { image: glitchtipMark },
  ironrag: { image: ironragMark },
  kubernetes: { image: kubernetesMark },
  linear: { image: linearMark, monochrome: true },
  notion: { image: notionMark },
  piping: { image: pipingMark },
  planfix: { image: planfixMark },
  slack: { image: slackMark },
  sonarqube: { image: sonarqubeMark },
  ssh: { Icon: Terminal },
  youtrack: { image: youtrackMark },
  sentry: { image: sentryMark, monochrome: true },
  grafana: { image: grafanaMark },
  victoriametrics: { image: victoriametricsMark, monochrome: true },
  prometheus: { image: prometheusMark },
  zabbix: { image: zabbixMark },
  wazuh: { Icon: Shield },
  bookstack: { image: bookstackMark },
  confluence: { image: confluenceMark },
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
        <input type="radio" name={name} value={provider} checked={value === provider} onChange={() => onChange(provider)} />
        <ConnectorMark provider={provider} />
        <span>{connectionProviderLabel(provider)}</span>
        <span className="ns-connector-indicator" aria-hidden="true"><Check size={14} strokeWidth={2.5} /></span>
      </label>)}
    </div>
  </fieldset>
}
