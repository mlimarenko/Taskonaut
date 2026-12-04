import { t } from "./i18n"
import { toolLabel } from "./tool-labels"

type PlanToolGap = { operation: string; requires: string }

/** One explicit deferred operation that lacks the builtin that reveals it. */
export function PlanToolGapLine({ gap }: { gap: PlanToolGap }) {
  return <p className="agent-graph-plan-wait">
    {t("editor.planToolGap", { operation: gap.operation, search: toolLabel(gap.requires) })}
  </p>
}
