import { useId, useLayoutEffect, useRef, useState, type ButtonHTMLAttributes, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";
import { cn } from "../../lib/utils";

type Option = {
  value: string;
  label: string;
  disabled?: boolean;
};

type AppSelectProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children" | "onChange" | "value"> & {
  value: string;
  options: readonly Option[];
  onValueChange: (value: string) => void;
  required?: boolean;
};

export function AppSelect({ value, options, onValueChange, className, disabled, required, ...props }: AppSelectProps) {
  const listId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const handledEscape = useRef(false);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const enabled = options.flatMap((option, index) => option.disabled ? [] : [index]);
  const valueIndex = options.findIndex((option) => option.value === value);
  const selected = valueIndex >= 0 ? valueIndex : enabled[0] ?? (options.length ? 0 : -1);
  const expanded = open && !disabled && options.length > 0;
  const activeId = active >= 0 ? `${listId}-${active}` : undefined;

  useLayoutEffect(() => {
    if (open && !expanded) setOpen(false);
  }, [open, expanded]);

  useLayoutEffect(() => {
    const button = trigger.current;
    const panel = list.current;
    if (!expanded || !button || !panel) return;

    const place = () => {
      const rect = button.getBoundingClientRect();
      const margin = 8;
      const gap = 4;
      const width = Math.min(Math.max(rect.width, 192), window.innerWidth - 2 * margin);
      panel.style.width = `${width}px`;
      panel.style.left = `${Math.max(margin, Math.min(rect.left, window.innerWidth - width - margin))}px`;
      const below = window.innerHeight - rect.bottom - gap - margin;
      const above = rect.top - gap - margin;
      const preferredHeight = Math.min(288, panel.scrollHeight + 2);
      const aboveTrigger = below < preferredHeight && above > below;
      panel.style.maxHeight = `${Math.max(0, Math.min(preferredHeight, aboveTrigger ? above : below))}px`;
      panel.style.top = `${aboveTrigger ? rect.top - gap - panel.offsetHeight : rect.bottom + gap}px`;
    };
    const dismissOutside = (event: PointerEvent) => {
      if (event.target instanceof Node && !button.contains(event.target) && !panel.contains(event.target)) setOpen(false);
    };
    const close = () => setOpen(false);
    const dialog = button.closest("dialog");
    place();
    const resize = new ResizeObserver(place);
    resize.observe(button);
    window.addEventListener("resize", place);
    window.addEventListener("blur", close);
    document.addEventListener("scroll", place, true);
    document.addEventListener("pointerdown", dismissOutside, true);
    dialog?.addEventListener("close", close);
    return () => {
      resize.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("blur", close);
      document.removeEventListener("scroll", place, true);
      document.removeEventListener("pointerdown", dismissOutside, true);
      dialog?.removeEventListener("close", close);
    };
  }, [expanded, options.length]);

  useLayoutEffect(() => {
    const panel = list.current;
    const item = activeId ? document.getElementById(activeId) : null;
    if (!expanded || !panel || !item) return;
    if (item.offsetTop < panel.scrollTop) {
      panel.scrollTop = item.offsetTop;
    } else if (item.offsetTop + item.offsetHeight > panel.scrollTop + panel.clientHeight) {
      panel.scrollTop = item.offsetTop + item.offsetHeight - panel.clientHeight;
    }
  }, [expanded, activeId]);

  const show = (key?: string) => {
    if (!options.length) return;
    const edge = key === "ArrowUp" || key === "End" ? enabled.at(-1) : enabled[0];
    setActive(key !== "Home" && key !== "End" && enabled.includes(selected) ? selected : edge ?? -1);
    setOpen(true);
  };

  const choose = (index: number) => {
    const option = options[index];
    if (!option || option.disabled) return;
    setOpen(false);
    if (option.value !== value) onValueChange(option.value);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    switch (event.key) {
      case "Escape":
        if (!expanded && !handledEscape.current) return;
        handledEscape.current = true;
        event.stopPropagation();
        setOpen(false);
        break;
      case "ArrowUp":
      case "ArrowDown": {
        if (!expanded) show(event.key);
        else {
          const index = enabled.indexOf(active);
          const next = event.key === "ArrowUp" ? Math.max(0, index - 1) : Math.min(enabled.length - 1, index + 1);
          setActive(enabled[next] ?? -1);
        }
        break;
      }
      case "Home":
      case "End":
        if (!expanded) show(event.key);
        else setActive((event.key === "Home" ? enabled[0] : enabled.at(-1)) ?? -1);
        break;
      case "Enter":
      case " ":
        if (expanded) choose(active);
        else show();
        break;
      default:
        return;
    }
    event.preventDefault();
  };

  const portal = expanded ? trigger.current?.closest("dialog") ?? document.body : null;
  return (
    <>
      <button
        {...props}
        ref={trigger}
        type="button"
        role="combobox"
        value={options[selected]?.value ?? ""}
        disabled={disabled}
        aria-expanded={expanded}
        aria-controls={expanded ? listId : undefined}
        aria-activedescendant={expanded ? activeId : undefined}
        aria-required={required}
        className={cn("flex h-10 min-w-0 items-center justify-between gap-2 rounded-md border border-border bg-background px-3 text-left text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background disabled:pointer-events-none disabled:opacity-50", className)}
        onClick={() => expanded ? setOpen(false) : show()}
        onBlur={() => { setOpen(false); handledEscape.current = false; }}
        onKeyDown={onKeyDown}
        onKeyUp={(event) => {
          if (event.key === "Escape" && handledEscape.current) {
            handledEscape.current = false;
            event.stopPropagation();
          }
        }}
      >
        <span className="truncate">{options[selected]?.label}</span>
        <ChevronDown aria-hidden="true" className={cn("h-4 w-4 shrink-0 text-muted-foreground motion-safe:transition-transform", expanded && "rotate-180")} />
      </button>
      {portal && createPortal(
        <div
          id={listId}
          ref={list}
          role="listbox"
          className="app-select-listbox app-scrollbar z-popover overflow-auto overscroll-contain rounded-lg border border-border bg-popover p-1 text-sm text-popover-foreground shadow-floating"
          style={{ position: "fixed" }}
          onMouseDown={(event) => event.preventDefault()}
        >
          {options.map((option, index) => (
            <div
              key={option.value}
              id={`${listId}-${index}`}
              role="option"
              aria-selected={index === selected}
              aria-disabled={option.disabled || undefined}
              data-value={option.value}
              className={cn(
                "flex min-h-8 items-center gap-2 rounded-md px-2 py-1.5",
                index === selected && "bg-primary/10 font-medium",
                option.disabled ? "cursor-not-allowed opacity-50" : "cursor-pointer",
                index === active && !option.disabled && "bg-muted",
              )}
              onPointerMove={() => { if (!option.disabled) setActive(index); }}
              onClick={() => choose(index)}
            >
              <Check aria-hidden="true" className={cn("h-4 w-4 shrink-0 text-primary", index !== selected && "invisible")} />
              <span className="min-w-0 break-words">{option.label}</span>
            </div>
          ))}
        </div>,
        portal,
      )}
    </>
  );
}
