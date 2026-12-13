import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { listenPackageProgress, PackageProgressBar, type PackageProgress } from "../project/package-progress";

export function ChatPackageProgress({ sessionId, clientTurnId, soleTurn }: {
  sessionId: string; clientTurnId: string; soleTurn: boolean;
}) {
  const [operations, setOperations] = useState<PackageProgress[]>([]);
  const sole = useRef(soleTurn);
  useLayoutEffect(() => { sole.current = soleTurn; }, [soleTurn]);
  useEffect(() => {
    let disposed = false;
    let unlisten: (() => void) | undefined;
    const known = new Set<string>();
    const finished = new Set<string>();
    void listenPackageProgress(progress => {
      if (disposed || progress.scope !== "agent" || progress.sessionId !== sessionId
          || (progress.clientTurnId ? progress.clientTurnId !== clientTurnId : !sole.current && !known.has(progress.requestId))
          || finished.has(progress.requestId)) return;
      known.add(progress.requestId);
      const terminal = progress.phase === "done" || progress.phase === "failed";
      if (terminal) finished.add(progress.requestId);
      setOperations(current => {
        const remaining = current.filter(row => row.requestId !== progress.requestId);
        return terminal ? remaining : [...remaining, progress];
      });
    }).then(stop => {
      if (disposed) stop();
      else unlisten = stop;
    }).catch(() => { /* Desktop events are unavailable in a standalone web view. */ });
    return () => { disposed = true; unlisten?.(); };
  }, [sessionId, clientTurnId]);

  return operations.map(row => (
    <div key={row.requestId} className="mt-2" data-chat-package-progress={row.requestId}>
      <PackageProgressBar progress={row} />
    </div>
  ));
}
