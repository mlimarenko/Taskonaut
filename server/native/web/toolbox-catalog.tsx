import { useState } from "react"
import { ArrowLeft, Cloud, Database, Server } from "lucide-react"
import {
  siApachecassandra, siClickhouse, siCockroachlabs, siCouchbase, siElasticsearch,
  siGooglebigquery, siGooglecloudspanner, siGooglecloudstorage, siGoogledataproc,
  siMongodb, siMysql, siNeo4j, siOceanbase, siPostgresql, siRedis, siScylladb,
  siSinglestore, siSnowflake, siTidb, siTrino, type SimpleIcon,
} from "simple-icons"
import { Button, Input } from "@/components/ui"
import { Notice } from "@/components/ui/alert"
import { listToolboxProfiles, type ToolboxProfile } from "./generated/api"
import { useI18n } from "./i18n"
import { Choice } from "./settings-choice"
import { useResource } from "./settings-state"

const marks: Record<string, SimpleIcon> = {
  postgres: siPostgresql, mysql: siMysql, clickhouse: siClickhouse, cockroachdb: siCockroachlabs,
  mongodb: siMongodb, neo4j: siNeo4j, redis: siRedis, cassandra: siApachecassandra,
  bigquery: siGooglebigquery, cloud_storage: siGooglecloudstorage, spanner: siGooglecloudspanner,
  dataproc: siGoogledataproc, elasticsearch: siElasticsearch, couchbase: siCouchbase,
  tidb: siTidb, trino: siTrino, oceanbase: siOceanbase, scylladb: siScylladb,
  singlestore: siSinglestore, snowflake: siSnowflake,
}

function SourceMark({ engine, cloud }: { engine: string; cloud?: boolean }) {
  const mark = marks[engine]
  const Icon = engine === "remote" ? Server : cloud ? Cloud : Database
  if (!mark) return <Icon className="ns-connector-mark" aria-hidden="true" />
  return <svg className="ns-connector-mark" viewBox="0 0 24 24" aria-hidden="true">
    <path d={mark.path} fill={`color-mix(in srgb, #${mark.hex} 75%, currentColor)`} />
  </svg>
}

export function useToolboxProfiles(active: boolean) {
  return useResource(active ? "/product/toolbox/profiles" : null, signal => listToolboxProfiles({ signal }).then(r => r.data))
}

export function SourceHeading({ engine, profiles, onChange, disabled }: {
  engine: string; profiles: ToolboxProfile[]; onChange: () => void; disabled?: boolean
}) {
  const { t } = useI18n()
  const profile = profiles.find(row => row.engine === engine)
  return <div className="ns-source-heading">
    <SourceMark engine={engine} cloud={profile?.google} />
    <strong>{engine === "remote" ? t("toolbox.remote") : profile?.label ?? engine}</strong>
    <Button type="button" variant="ghost" disabled={disabled} onClick={onChange}>{t("toolbox.changeSource")}</Button>
  </div>
}

const groups: ToolboxProfile["group"][] = ["sql", "analytics", "documents", "cache", "distributed", "graph", "search", "cloud"]

export function SourcePicker({ resource, onPick, onBack }: {
  resource: ReturnType<typeof useToolboxProfiles>; onPick: (engine: string) => void; onBack?: () => void
}) {
  const { t } = useI18n()
  const [search, setSearch] = useState("")
  const [category, setCategory] = useState("all")
  const { data, loading, error, refresh } = resource
  const filter = search.trim().toLowerCase()
  const results = data?.filter(item => (category === "all" || category === item.group)
    && `${item.label} ${item.engine} ${t(`toolbox.group.${item.group}`)}`.toLowerCase().includes(filter)) ?? []
  return <div className="ns-source-catalog">
    <div className="ns-source-search">
      {onBack && <Button variant="ghost" size="icon" aria-label={t("toolbox.back")} type="button" onClick={onBack}><ArrowLeft /></Button>}
      {!!data?.length && <Input type="search" aria-label={t("toolbox.search")} placeholder={t("toolbox.search")} value={search}
        onChange={event => setSearch(event.target.value)} onKeyDown={event => {
          if (event.key === "Enter") {
            event.preventDefault()
            if (results.length === 1) onPick(results[0].engine)
          }
        }} />}
      {!!data?.length && <Choice label={t("toolbox.category")} value={category} onChange={setCategory}
        options={[{ value: "all", label: t("toolbox.allSources") }, ...groups.filter(group => data.some(row => row.group === group))
          .map(group => ({ value: group, label: t(`toolbox.group.${group}`) }))]} />}
      <Button variant="outline" type="button" onClick={() => onPick("remote")}><Server />{t("toolbox.remote")}</Button>
    </div>
    {loading ? <p role="status">{t("settings.loading")}</p> : error ? <>
      <Notice error>{error}</Notice><Button type="button" variant="outline" onClick={refresh}>{t("settings.tryAgain")}</Button>
    </> : !data?.length ? <p className="ns-help">{t("toolbox.unavailable")}</p>
      : !results.length ? <p role="status">{t("toolbox.noMatches")}</p>
        : <div className="ns-connector-grid">
          {results.map(item => <Button key={item.engine} type="button" variant="secondary" onClick={() => onPick(item.engine)}>
            <SourceMark engine={item.engine} cloud={item.google} /><span>{item.label}</span>
          </Button>)}
        </div>}
  </div>
}
