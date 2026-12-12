import type { ReactNode } from "react";

export function ChatWorkspace({ history, dock }: { history: ReactNode; dock: ReactNode }) {
  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {history}
      {dock}
    </div>
  );
}
