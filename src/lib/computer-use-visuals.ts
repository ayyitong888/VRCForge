import type { CSSProperties } from "react";
import type { ThemeMode } from "./app-preferences";

export type ComputerUseVisualPhase =
  | "starting"
  | "running"
  | "waiting_for_user"
  | "completed"
  | "error"
  | "stopping";

type ComputerUseVisualProperties = CSSProperties & Record<`--computer-use-${string}`, string>;

function themeToken(element: Element, name: string): string {
  return getComputedStyle(element).getPropertyValue(name).trim();
}

function hslTokenToHex(token: string): string {
  const match = token.match(/^(-?[\d.]+)(?:deg)?[,\s]+([\d.]+)%[,\s]+([\d.]+)%$/);
  if (!match) return "";
  const hue = ((Number(match[1]) % 360) + 360) % 360 / 60;
  const saturation = Math.min(1, Math.max(0, Number(match[2]) / 100));
  const lightness = Math.min(1, Math.max(0, Number(match[3]) / 100));
  const chroma = (1 - Math.abs(2 * lightness - 1)) * saturation;
  const secondary = chroma * (1 - Math.abs((hue % 2) - 1));
  const base = lightness - chroma / 2;
  const channels = hue < 1 ? [chroma, secondary, 0] : hue < 2 ? [secondary, chroma, 0]
    : hue < 3 ? [0, chroma, secondary] : hue < 4 ? [0, secondary, chroma]
      : hue < 5 ? [secondary, 0, chroma] : [chroma, 0, secondary];
  return "#" + channels.map((value) => Math.round((value + base) * 255).toString(16).padStart(2, "0")).join("");
}

export function resolveComputerUseAccentHex(): string {
  if (typeof document === "undefined") return "";
  return hslTokenToHex(themeToken(document.documentElement, "--primary"));
}

/** Resolve CSS tokens to the native overlay's hex colors and device-independent radius. */
export function resolveComputerUseAppearance(theme: ThemeMode) {
  const root = typeof document === "undefined" ? null : document.documentElement;
  const style = root ? getComputedStyle(root) : null;
  const color = (name: string) => hslTokenToHex(style?.getPropertyValue(name).trim() || "");
  const radius = style?.getPropertyValue("--radius").trim().match(/^([\d.]+)(px|rem)$/);
  return {
    theme,
    accent: color("--primary"),
    card: color("--card"),
    border: color("--border"),
    foreground: color("--foreground"),
    muted: color("--muted-foreground"),
    radius: radius ? Number(radius[1]) * (radius[2] === "rem" ? (Number.parseFloat(style?.fontSize || "16") || 16) : 1) : undefined,
  };
}

export function resolveComputerUseVisualTokens(theme: ThemeMode, phase: ComputerUseVisualPhase) {
  const phaseColor = {
    waiting_for_user: "#d97706",
    completed: "#16a34a",
    error: "hsl(var(--destructive))",
  } as const;
  const style: ComputerUseVisualProperties = {
    "--computer-use-accent": phaseColor[phase as keyof typeof phaseColor] || "hsl(var(--primary))",
    "--computer-use-peak": theme === "dark" ? "0.22" : "0.16",
  };
  return { palette: `semantic-${theme}`, style };
}
