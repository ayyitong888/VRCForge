import { forwardRef, type ReactNode, useCallback, useLayoutEffect, useRef } from "react";
import { cn } from "../../lib/utils";

export type ModalShellProps = {
  open: boolean;
  children: ReactNode;
  onClose?: () => void;
  canDismiss?: boolean | (() => boolean);
  closeOnBackdrop?: boolean;
  covered?: boolean;
  initialFocusRef?: React.RefObject<HTMLElement | null>;
  restoreFocus?: boolean;
  labelledBy?: string;
  describedBy?: string;
  className?: string;
  testId?: string;
  dataAttributes?: Record<`data-${string}`, string | boolean | undefined>;
};

export const ModalShell = forwardRef<HTMLDialogElement, ModalShellProps>(function ModalShell({
  open,
  children,
  onClose,
  canDismiss = true,
  closeOnBackdrop = true,
  covered = false,
  initialFocusRef,
  restoreFocus = true,
  labelledBy,
  describedBy,
  className,
  testId,
  dataAttributes,
}, forwardedRef) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const backdropPointer = useRef<number | null>(null);
  const setRef = useCallback((dialog: HTMLDialogElement | null) => {
    dialogRef.current = dialog;
    if (typeof forwardedRef === "function") return forwardedRef(dialog);
    if (forwardedRef) forwardedRef.current = dialog;
  }, [forwardedRef]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) return;
    const opener = document.activeElement;
    dialog.showModal();
    initialFocusRef?.current?.focus();
    return () => {
      dialog.close();
      backdropPointer.current = null;
      if (restoreFocus && opener instanceof HTMLElement) {
        // A nested modal can still be closing during this cleanup.
        queueMicrotask(() => {
          if (!dialog.open && opener.isConnected && document.activeElement === document.body) opener.focus({ preventScroll: true });
        });
      }
    };
  }, [initialFocusRef, open, restoreFocus]);

  if (!open) return null;

  function dismiss() {
    if (typeof canDismiss === "function" ? canDismiss() : canDismiss) onClose?.();
  }

  return (
    <dialog
      ref={setRef}
      aria-labelledby={labelledBy}
      aria-describedby={describedBy}
      aria-hidden={covered || undefined}
      data-modal-shell={testId || true}
      {...dataAttributes}
      onCancel={(event) => {
        if (event.target !== event.currentTarget) return;
        event.preventDefault();
        dismiss();
      }}
      className={cn(
        "fixed inset-0 z-modal m-0 h-full max-h-none w-full max-w-none bg-transparent p-0 text-foreground backdrop:bg-black/45",
        covered && "opacity-0 backdrop:bg-transparent",
      )}
    >
      <div
        className="flex h-full w-full items-center justify-center p-5"
        onPointerDown={(event) => {
          backdropPointer.current = closeOnBackdrop && event.button === 0 && event.target === event.currentTarget
            ? event.pointerId
            : null;
        }}
        onPointerUp={(event) => {
          const startedOutside = backdropPointer.current === event.pointerId;
          backdropPointer.current = null;
          if (startedOutside && event.target === event.currentTarget) dismiss();
        }}
        onPointerCancel={() => { backdropPointer.current = null; }}
      >
        <div className={cn(
          "max-h-[calc(100vh-2rem)] w-[min(32rem,calc(100vw-3rem))] overflow-y-auto rounded-xl border border-border bg-card p-5 text-foreground shadow-modal",
          className,
        )}>
          {children}
        </div>
      </div>
    </dialog>
  );
});
