import React, { useId } from "react"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import type {
  AgentGraphDefinitionOutput, ResultArtifactRequirementOutput, ResultContractOutput,
  ResultEvidenceRequirement, ResultInput, ResultOutput,
} from "./generated/api"
import { useI18n } from "./i18n"

type Node = AgentGraphDefinitionOutput["nodes"][number]
type Contract = ResultContractOutput
type EvidenceKind = ResultEvidenceRequirement["kind"]
type FieldType = ResultInput["type"]

const fieldTypes: readonly FieldType[] = ["string", "integer", "number", "boolean", "object", "array", "null"]
const evidenceKinds: readonly EvidenceKind[] = ["revision", "source", "target", "acceptance"]

export function defaultResultContract(terminalEdges: readonly string[]): Contract {
  return {
    version: 1,
    terminal_edges: terminalEdges.length ? [terminalEdges[0]] : [],
    inputs: [],
    outputs: [],
    predicate: null,
    required_artifacts: [],
    evidence: [{ kind: "revision" }],
  }
}

function ResultType({ value, onChange, label }: { value: FieldType; onChange: (value: FieldType) => void; label: string }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label>
    <Select value={value} onValueChange={next => onChange(next as FieldType)}>
      <SelectTrigger id={id}><SelectValue /></SelectTrigger>
      <SelectContent>{fieldTypes.map(type => <SelectItem key={type} value={type}>{type}</SelectItem>)}</SelectContent>
    </Select>
  </div>
}

function TypedFields({ label, values, addLabel, onChange }: {
  label: string
  values: readonly (ResultInput | ResultOutput)[]
  addLabel: string
  onChange: (values: (ResultInput | ResultOutput)[]) => void
}) {
  const { t } = useI18n()
  return <section className="agent-graph-node-fields"><h3>{label}</h3>
    {values.map((item, index) => <div className="agent-graph-result-row" key={index}>
      <div className="ns-field"><Label htmlFor={`typed-${label}-${index}`}>{t("resultContract.name")}</Label>
        <Input id={`typed-${label}-${index}`} required maxLength={100} pattern="[a-z][a-z0-9_]{0,63}"
          value={item.name} onChange={event => onChange(values.map((value, at) => at === index ? { ...value, name: event.target.value } : value))} /></div>
      <ResultType label={t("resultContract.type")} value={item.type}
        onChange={type => onChange(values.map((value, at) => at === index ? { ...value, type } : value))} />
      <Button type="button" variant="outline" onClick={() => onChange(values.filter((_, at) => at !== index))}>{t("graphFields.remove")}</Button>
    </div>)}
    <Button type="button" variant="outline" disabled={values.length >= 32}
      onClick={() => onChange([...values, { name: "", type: "string" }])}>{addLabel}</Button>
  </section>
}

function ArtifactRequirements({ values, onChange }: {
  values: readonly ResultArtifactRequirementOutput[]
  onChange: (values: ResultArtifactRequirementOutput[]) => void
}) {
  const { t } = useI18n()
  return <section className="agent-graph-node-fields"><h3>{t("resultContract.artifacts")}</h3>
    <p className="ns-muted">{t("resultContract.artifactsHelp")}</p>
    {values.map((item, index) => <div className="agent-graph-result-artifact-row" key={index}>
      <div className="ns-field"><Label htmlFor={`artifact-name-${index}`}>{t("resultContract.artifactName")}</Label>
        <Input id={`artifact-name-${index}`} required maxLength={500} value={item.name}
          onChange={event => onChange(values.map((value, at) => at === index ? { ...value, name: event.target.value } : value))} /></div>
      <div className="ns-field"><Label htmlFor={`artifact-media-${index}`}>{t("resultContract.mediaType")}</Label>
        <Input id={`artifact-media-${index}`} maxLength={150} value={item.media_type ?? ""}
          onChange={event => onChange(values.map((value, at) => at === index ? { ...value, media_type: event.target.value || null } : value))} /></div>
      <div className="ns-field"><Label htmlFor={`artifact-bytes-${index}`}>{t("resultContract.minBytes")}</Label>
        <Input id={`artifact-bytes-${index}`} type="number" min={0} max={20971520} step={1} value={item.min_bytes}
          onChange={event => { if (event.target.value !== "") onChange(values.map((value, at) => at === index ? { ...value, min_bytes: event.target.valueAsNumber } : value)) }} /></div>
      <Button type="button" variant="outline" onClick={() => onChange(values.filter((_, at) => at !== index))}>{t("graphFields.remove")}</Button>
    </div>)}
    <Button type="button" variant="outline" disabled={values.length >= 16}
      onClick={() => onChange([...values, { name: "", media_type: null, min_bytes: 1 }])}>{t("resultContract.addArtifact")}</Button>
  </section>
}

export function ResultContractFields({ contract, nodes, terminalEdges, onChange }: {
  contract: Contract | null
  nodes: readonly Node[]
  terminalEdges: readonly { id: string; label: string }[]
  onChange: (contract: Contract | null) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const enabled = contract !== null
  const update = (next: Partial<Contract>) => { if (contract) onChange({ ...contract, ...next }) }
  return <fieldset className="agent-graph-fields"><legend>{t("resultContract.title")}</legend>
    <p>{t("resultContract.help")}</p>
    <label className="agent-graph-check"><Checkbox checked={enabled}
      onCheckedChange={value => onChange(value === true ? defaultResultContract(terminalEdges.map(edge => edge.id)) : null)} />
      <span>{t("resultContract.enable")}</span></label>
    {contract && <>
      <section className="agent-graph-node-fields"><h3>{t("resultContract.terminalEdges")}</h3>
        <p className="ns-muted">{t("resultContract.terminalEdgesHelp")}</p>
        {terminalEdges.map(edge => <label key={edge.id} className="agent-graph-check"><Checkbox
          checked={contract.terminal_edges.includes(edge.id)}
          onCheckedChange={value => update({ terminal_edges: value === true
            ? [...contract.terminal_edges, edge.id]
            : contract.terminal_edges.filter(item => item !== edge.id) })} />
          <span>{edge.label}</span></label>)}
      </section>
      <TypedFields label={t("resultContract.inputs")} values={contract.inputs} addLabel={t("resultContract.addInput")}
        onChange={values => update({ inputs: values as ResultInput[] })} />
      <section className="agent-graph-node-fields"><h3>{t("resultContract.outputs")}</h3>
        <p className="ns-muted">{t("resultContract.outputsHelp", {
          names: nodes.flatMap(node => node.outputs).join(", ") || t("graphFields.none"),
        })}</p>
        <TypedFields label={t("resultContract.typedOutputs")} values={contract.outputs} addLabel={t("resultContract.addOutput")}
          onChange={values => update({ outputs: values as ResultOutput[] })} />
      </section>
      <div className="ns-field"><Label htmlFor={`${id}-predicate`}>{t("resultContract.predicate")}</Label>
        <Textarea id={`${id}-predicate`} maxLength={1000} rows={3} value={contract.predicate ?? ""}
          onChange={event => update({ predicate: event.target.value || null })} />
        <p className="ns-muted">{t("resultContract.predicateHelp")}</p></div>
      <ArtifactRequirements values={contract.required_artifacts}
        onChange={required_artifacts => update({ required_artifacts })} />
      <section className="agent-graph-node-fields"><h3>{t("resultContract.evidence")}</h3>
        <p className="ns-muted">{t("resultContract.evidenceHelp")}</p>
        {evidenceKinds.map(kind => <label key={kind} className="agent-graph-check"><Checkbox
          checked={contract.evidence.some(item => item.kind === kind)}
          onCheckedChange={value => update({ evidence: value === true
            ? [...contract.evidence, { kind }]
            : contract.evidence.filter(item => item.kind !== kind) })} />
          <span>{t(`resultContract.evidenceKind.${kind}`)}</span></label>)}
      </section>
    </>}
  </fieldset>
}
