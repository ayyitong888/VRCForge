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

type ComputerUseVisualTokens = {
  palette: string;
  style: ComputerUseVisualProperties;
};

export type ComputerUseAppearance = {
  theme: ThemeMode;
  accent: string;
  cardRgb: string;
  border: string;
  foreground: string;
  mutedForeground: string;
  radius: string;
};

const PHASE_TOKENS: Record<
  ComputerUseVisualPhase,
  {
    glowOpacity: string;
    edgeOpacity: string;
    pulseDuration: string;
    shimmerOpacity: string;
    shimmerDuration: string;
    motionPlay: string;
  }
> = {
  starting: {
    glowOpacity: "0.2",
    edgeOpacity: "0",
    pulseDuration: "2.2s",
    shimmerOpacity: "0.85",
    shimmerDuration: "1.8s",
    motionPlay: "running",
  },
  running: {
    glowOpacity: "0.15",
    edgeOpacity: "0",
    pulseDuration: "2.6s",
    shimmerOpacity: "0.6",
    shimmerDuration: "2.6s",
    motionPlay: "running",
  },
  waiting_for_user: {
    glowOpacity: "0.11",
    edgeOpacity: "0",
    pulseDuration: "3.2s",
    shimmerOpacity: "0.25",
    shimmerDuration: "3.2s",
    motionPlay: "running",
  },
  completed: {
    glowOpacity: "0.08",
    edgeOpacity: "0",
    pulseDuration: "3.6s",
    shimmerOpacity: "0.12",
    shimmerDuration: "3.6s",
    motionPlay: "paused",
  },
  error: {
    glowOpacity: "0.1",
    edgeOpacity: "0",
    pulseDuration: "3.6s",
    shimmerOpacity: "0.12",
    shimmerDuration: "3.6s",
    motionPlay: "paused",
  },
  stopping: {
    glowOpacity: "0.07",
    edgeOpacity: "0",
    pulseDuration: "3.2s",
    shimmerOpacity: "0.18",
    shimmerDuration: "2.6s",
    motionPlay: "paused",
  },
};

function readThemeToken(name: string, fallback: string): string {
  if (typeof document === "undefined") return fallback;
  try {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
  } catch {
    return fallback;
  }
}

function hslTokenToRgb(token: string): string {
  const match = token.match(/^([\d.]+)(?:deg)?[\s,]+([\d.]+)%[\s,]+([\d.]+)%$/);
  if (!match) return token;
  const h = ((Number(match[1]) % 360) + 360) % 360;
  const s = Math.max(0, Math.min(1, Number(match[2]) / 100));
  const l = Math.max(0, Math.min(1, Number(match[3]) / 100));
  const chroma = (1 - Math.abs(2 * l - 1)) * s;
  const x = chroma * (1 - Math.abs((h / 60) % 2 - 1));
  const m = l - chroma / 2;
  const [r, g, b] = h < 60 ? [chroma, x, 0] : h < 120 ? [x, chroma, 0] : h < 180 ? [0, chroma, x]
    : h < 240 ? [0, x, chroma] : h < 300 ? [x, 0, chroma] : [chroma, 0, x];
  return [r, g, b].map((channel) => Math.round((channel + m) * 255)).join(" ");
}

/** Read the current app theme once at the request/UI boundary for native parity. */
export function resolveComputerUseAppearance(theme: ThemeMode): ComputerUseAppearance {
  const card = readThemeToken("--card", "0 0% 100%");
  return {
    theme,
    accent: resolveComputerUseAccentHex(),
    cardRgb: hslTokenToRgb(card),
    border: readThemeToken("--border", "220 13% 91%"),
    foreground: readThemeToken("--foreground", "222 47% 11%"),
    mutedForeground: readThemeToken("--muted-foreground", "215 16% 47%"),
    radius: readThemeToken("--radius", "0.75rem"),
  };
}

/**
 * Resolves the app theme accent (`--primary`, "H S% L%") to a `#rrggbb` hex
 * string so it can travel to the native overlay as an independent parameter.
 * Returns "" when the token is missing or unparsable; the native side then
 * falls back to its built-in light/dark palette accents.
 */
export function resolveComputerUseAccentHex(): string {
  if (typeof window === "undefined" || typeof document === "undefined") {
    return "";
  }
  let raw = "";
  try {
    raw = getComputedStyle(document.documentElement).getPropertyValue("--primary").trim();
  } catch {
    return "";
  }
  const match = raw.match(/^([\d.]+)(?:deg)?[,\s]+([\d.]+)%[,\s]+([\d.]+)%$/);
  if (!match) {
    return "";
  }
  const hue = Number(match[1]);
  const saturation = Number(match[2]) / 100;
  const lightness = Number(match[3]) / 100;
  if (!Number.isFinite(hue) || !Number.isFinite(saturation) || !Number.isFinite(lightness)) {
    return "";
  }
  const chroma = (1 - Math.abs(2 * lightness - 1)) * Math.max(0, Math.min(saturation, 1));
  const huePrime = (((hue % 360) + 360) % 360) / 60;
  const secondary = chroma * (1 - Math.abs((huePrime % 2) - 1));
  let channels: [number, number, number];
  if (huePrime < 1) channels = [chroma, secondary, 0];
  else if (huePrime < 2) channels = [secondary, chroma, 0];
  else if (huePrime < 3) channels = [0, chroma, secondary];
  else if (huePrime < 4) channels = [0, secondary, chroma];
  else if (huePrime < 5) channels = [secondary, 0, chroma];
  else channels = [chroma, 0, secondary];
  const base = Math.max(0, Math.min(lightness, 1)) - chroma / 2;
  const toHex = (value: number) =>
    Math.max(0, Math.min(255, Math.round((value + base) * 255)))
      .toString(16)
      .padStart(2, "0");
  return `#${toHex(channels[0])}${toHex(channels[1])}${toHex(channels[2])}`;
}

/**
 * Maps Computer Use state onto semantic app theme colors. Future color themes
 * only need to provide the standard theme tokens or add a palette resolver here.
 */
export function resolveComputerUseVisualTokens(
  theme: ThemeMode,
  phase: ComputerUseVisualPhase,
): ComputerUseVisualTokens {
  const phaseTokens = PHASE_TOKENS[phase];
  const restOpacity = (Number(phaseTokens.glowOpacity) * 0.68).toFixed(2);
  const appearance = resolveComputerUseAppearance(theme);
  return {
    palette: `semantic-${theme}`,
    style: {
      "--computer-use-accent": "hsl(var(--primary))",
      "--computer-use-on-accent": "hsl(var(--primary-foreground))",
      "--computer-use-surface": `hsl(var(--card) / ${theme === "dark" ? "0.82" : "0.86"})`,
      "--computer-use-card-rgb": appearance.cardRgb,
      "--computer-use-border": appearance.border,
      "--computer-use-foreground": appearance.foreground,
      "--computer-use-muted-foreground": appearance.mutedForeground,
      "--computer-use-radius": appearance.radius,
      "--computer-use-surface-muted": `hsl(var(--primary) / ${theme === "dark" ? "0.16" : "0.09"})`,
      "--computer-use-outline": "transparent",
      "--computer-use-glow-opacity": phaseTokens.glowOpacity,
      "--computer-use-glow-rest-opacity": restOpacity,
      "--computer-use-edge-opacity": phaseTokens.edgeOpacity,
      "--computer-use-pulse-duration": phaseTokens.pulseDuration,
      "--computer-use-shimmer-opacity": phaseTokens.shimmerOpacity,
      "--computer-use-shimmer-duration": phaseTokens.shimmerDuration,
      "--computer-use-motion-play": phaseTokens.motionPlay,
    },
  };
}
