import { useTranslation } from "react-i18next";
import { asRecord } from "../../lib/runtime-parsing";

export function asDirectoryResult(value: unknown) {
  const record = asRecord(value);
  if (typeof record?.path !== "string" || !Array.isArray(record.entries)) return null;
  const entries = record.entries.flatMap((value: unknown) => {
    const entry = asRecord(value);
    if (typeof entry?.name !== "string" || typeof entry.path !== "string") return [];
    const type = entry.type === "directory" || entry.type === "file" ? entry.type : "other";
    return [{ name: entry.name, path: entry.path, type }];
  });
  return {
    path: record.path,
    entries,
    total: typeof record.totalCount === "number" ? record.totalCount : entries.length,
    hasMore: record.hasMore === true || record.truncated === true,
  };
}

export function DirectoryToolResult({ result }: { result: NonNullable<ReturnType<typeof asDirectoryResult>> }) {
  const { t } = useTranslation();
  return <div className="space-y-2 font-sans" data-directory-tool-result>
    <p className="[overflow-wrap:anywhere]" title={result.path}>{result.path}</p>
    <p>{t("agent.timeline.directoryEntries", { shown: result.entries.length, total: result.total })}
      {result.hasMore ? ` · ${t("agent.timeline.directoryHasMore")}` : null}</p>
    <ul className="divide-y divide-border/60">
      {result.entries.map((entry) => <li key={entry.path} className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-2 py-1">
        <span className="text-foreground [overflow-wrap:anywhere]" title={entry.path}>{entry.name}</span>
        <span>{t(`agent.timeline.directoryKind.${entry.type}`)}</span>
        <span className="col-span-2 [overflow-wrap:anywhere]">{entry.path}</span>
      </li>)}
    </ul>
  </div>;
}
