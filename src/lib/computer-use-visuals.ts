import type { CSSProperties } from "react";
import type { ThemeMode } from "./app-preferences";
import { parseThemeColor } from "./theme-color";

export type ComputerUseVisualPhase =
  | "starting"
  | "running"
  | "waiting_for_user"
  | "completed"
  | "error"
  | "stopping";

type ComputerUseVisualProperties = CSSProperties & Record<`--computer-use-${string}`, string>;

export function resolveComputerUseAccentHex(): string {
  if (typeof document === "undefined") return "";
  return parseThemeColor(getComputedStyle(document.documentElement).getPropertyValue("--primary")) ?? "";
}

export type ComputerUseAppearance = {
  theme: ThemeMode;
  palette: string;
  background: string;
  accent: string;
  primaryForeground: string;
  card: string;
  border: string;
  mutedSurface: string;
  foreground: string;
  muted: string;
  warning: string;
  success: string;
  destructive: string;
  destructiveForeground: string;
  radius: number;
};

/** Resolve CSS tokens to the native overlay's fully-resolved appearance snapshot. */
export function resolveComputerUseAppearance(theme: ThemeMode, palette?: string): ComputerUseAppearance {
  const root = typeof document === "undefined" ? null : document.documentElement;
  const style = root ? getComputedStyle(root) : null;
  let probe: HTMLSpanElement | undefined;
  const color = (name: string) => {
    const channels = style?.getPropertyValue(name) ?? "";
    const hex = parseThemeColor(channels);
    if (hex) return hex;
    // CSS variables can keep calc() as text until a color property consumes it.
    if (!root || !CSS.supports("color", `hsl(${channels})`)) return "#000000";
    if (!probe) {
      probe = document.createElement("span");
      probe.hidden = true;
      root.append(probe);
    }
    probe.style.color = `hsl(${channels})`;
    return parseThemeColor(getComputedStyle(probe).color) ?? "#000000";
  };
  const radius = style?.getPropertyValue("--radius").trim().match(/^(-?\d*\.?\d+)(px|rem)$/);
  const radiusPx = radius ? Number(radius[1]) * (radius[2] === "rem" ? Number.parseFloat(style?.fontSize || "16px") : 1) : 12;
  try {
    return {
      theme,
      palette: palette || root?.dataset.vrcforgePalette || "default",
      background: color("--background"),
      accent: color("--primary"),
      primaryForeground: color("--primary-foreground"),
      card: color("--card"),
      border: color("--border"),
      mutedSurface: color("--muted"),
      foreground: color("--foreground"),
      muted: color("--muted-foreground"),
      warning: color("--warning"),
      success: color("--success"),
      destructive: color("--destructive"),
      destructiveForeground: color("--destructive-foreground"),
      radius: Math.min(24, Math.max(0, radiusPx)),
    };
  } finally {
    probe?.remove();
  }
}

export function resolveComputerUseVisualTokens(theme: ThemeMode, phase: ComputerUseVisualPhase) {
  const phaseColor = {
    waiting_for_user: "hsl(var(--warning))",
    completed: "hsl(var(--success))",
    error: "hsl(var(--destructive))",
  } as const;
  const style: ComputerUseVisualProperties = {
    "--computer-use-accent": phaseColor[phase as keyof typeof phaseColor] || "hsl(var(--primary))",
    "--computer-use-peak": theme === "dark" ? "0.22" : "0.16",
  };
  return { palette: `semantic-${theme}`, style };
}
