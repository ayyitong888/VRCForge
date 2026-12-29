import { useTranslation } from "react-i18next";
import type { AgentApproval } from "../../lib/api";
import { presentApproval } from "../../lib/approval-presentation";

function display(value: unknown): string {
  if (value === undefined) return "∅";
  if (typeof value === "string") return value;
  return JSON.stringify(value, null, 2);
}

export function TransactionDiff({ approval }: { approval: AgentApproval }) {
  const { t } = useTranslation();
  if (approval.targetTool !== "vrcforge_execute_transaction") return null;
  const { scope, writeGroup } = approval.preview ?? {};
  const diff = Array.isArray(scope?.diff) ? scope.diff : undefined;
  const writers = new Map(writeGroup?.writers?.map(writer => [writer.id, writer]));
  const unknown = t("approval.transaction.unknown");
  const dirty = scope?.memory?.scene?.dirty;
  const reads = writeGroup?.reads;
  const inventory = [
    ["objects", scope?.objects && Object.entries(scope.objects).map(([id, path]) => `${path} · ${id}`)],
    ["directories", scope?.directories],
    ["existing", scope?.existing],
    ["absent", scope?.absent],
  ] as const;
  return (
    <div className="my-2 grid min-w-0 gap-2 text-xs leading-relaxed text-foreground [overflow-wrap:anywhere]">
      <div>
        <p className="font-medium">{presentApproval(approval, t).transactionPlan}</p>
        {scope?.saveCallbacksMayAffectOtherAssets && <p>{t("approval.transaction.callbacks")}</p>}
        <p className="text-warning">{t("approval.transaction.failure")}</p>
      </div>
      <dl className="grid min-w-0 gap-1">
        <div>
          <dt className="inline text-muted-foreground">{t("approval.presentation.project")} </dt>
          <dd className="inline">{scope?.project || approval.projectRoot || unknown}</dd>
        </div>
        <div>
          <dt className="inline text-muted-foreground">{t("approval.transaction.scene")} </dt>
          <dd className="inline">
            {scope?.scene || unknown}{scope?.sceneHandle != null && ` (#${scope.sceneHandle})`}
            {typeof dirty === "boolean" && ` · ${t(dirty ? "approval.transaction.dirty" : "approval.transaction.clean")}`}
          </dd>
        </div>
        {writeGroup && (
          <div>
            <dt className="text-muted-foreground">{t("approval.transaction.reads")}</dt>
            {reads?.length ? reads.map(read => (
              <dd key={read.stepId}>{read.stepId} · {read.runtimeTool || unknown}</dd>
            )) : <dd>{reads ? t("approval.transaction.none") : unknown}</dd>}
          </div>
        )}
        {inventory.map(([field, items]) => (
          <div key={field}>
            <dt className="text-muted-foreground">{t(`approval.transaction.${field}`)}</dt>
            <dd className="whitespace-pre-wrap font-mono">
              {items ? items.join("\n") || t("approval.transaction.none") : unknown}
            </dd>
          </div>
        ))}
      </dl>
      <div className="font-medium">{t("approval.transaction.operations")} · {diff?.length ?? unknown}</div>
      {diff?.map(({ id, op, before, after }) => {
        const writer = writers.get(id);
        return (
          <section key={id} className="min-w-0 rounded border border-border p-2">
            {writeGroup && <div className="text-muted-foreground">
              {t("approval.transaction.source")} {writer?.sourceStepId || unknown} → {writer?.tool || unknown}
            </div>}
            <strong>{id} · {op}</strong>
            {Object.entries(before).map(([key, value]) => (
              <pre key={key} className="whitespace-pre-wrap break-all text-muted-foreground">− {key} = {display(value)}</pre>
            ))}
            {Object.entries(after).map(([key, value]) => (
              <pre key={key} className="whitespace-pre-wrap break-all">+ {key} = {display(value)}</pre>
            ))}
          </section>
        );
      })}
    </div>
  );
}
