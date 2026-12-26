import type { AgentApproval } from "../../lib/api";

function display(value: unknown): string {
  if (value === undefined) return "∅";
  if (typeof value === "string") return value;
  return JSON.stringify(value, null, 2);
}

export function TransactionDiff({ approval }: { approval: AgentApproval }) {
  if (approval.targetTool !== "vrcforge_execute_transaction") return null;
  const scope = approval.preview?.scope as { diff?: Array<{
    id: string; op: string; before: Record<string, unknown>; after: Record<string, unknown>;
  }>; existing?: string[]; absent?: string[] } | undefined;
  if (!Array.isArray(scope?.diff)) return null;
  return (
    <div className="my-2 grid min-w-0 gap-2 text-xs">
      {scope.diff.map(({ id, op, before, after }) => (
        <section key={id} className="min-w-0 rounded border border-border p-2">
          <strong className="break-all">{id} · {op}</strong>
          {Object.entries(before).map(([key, value]) => (
            <pre key={key} className="whitespace-pre-wrap break-all text-muted-foreground">− {key} = {display(value)}</pre>
          ))}
          {Object.entries(after).map(([key, value]) => (
            <pre key={key} className="whitespace-pre-wrap break-all">+ {key} = {display(value)}</pre>
          ))}
        </section>
      ))}
      <div className="break-all font-mono">
        {scope.existing?.map(path => <div key={path}>~ {path}</div>)}
        {scope.absent?.map(path => <div key={path}>+ {path}</div>)}
      </div>
    </div>
  );
}
