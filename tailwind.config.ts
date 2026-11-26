import type { Config } from "tailwindcss";

export default {
  darkMode: ["class"],
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      fontSize: {
        "2xs": ["0.6875rem", { lineHeight: "1rem" }],
        "chat-body": ["0.9375rem", { lineHeight: "1.625" }],
        "chat-detail": ["0.8125rem", { lineHeight: "1.25rem" }],
      },
      colors: {
        border: "hsl(var(--border))",
        input: "hsl(var(--input))",
        ring: "hsl(var(--ring))",
        background: "hsl(var(--background))",
        foreground: "hsl(var(--foreground))",
        primary: {
          DEFAULT: "hsl(var(--primary))",
          foreground: "hsl(var(--primary-foreground))",
        },
        secondary: {
          DEFAULT: "hsl(var(--secondary))",
          foreground: "hsl(var(--secondary-foreground))",
        },
        muted: {
          DEFAULT: "hsl(var(--muted))",
          foreground: "hsl(var(--muted-foreground))",
        },
        destructive: {
          DEFAULT: "hsl(var(--destructive))",
          foreground: "hsl(var(--destructive-foreground))",
        },
        success: {
          DEFAULT: "hsl(var(--success))",
          foreground: "hsl(var(--success-foreground))",
        },
        warning: {
          DEFAULT: "hsl(var(--warning))",
          foreground: "hsl(var(--warning-foreground))",
        },
        info: {
          DEFAULT: "hsl(var(--info))",
          foreground: "hsl(var(--info-foreground))",
        },
        card: {
          DEFAULT: "hsl(var(--card))",
          foreground: "hsl(var(--card-foreground))",
        },
        popover: {
          DEFAULT: "hsl(var(--popover))",
          foreground: "hsl(var(--popover-foreground))",
        },
        accent: "hsl(var(--muted))",
        sidebar: "hsl(var(--sidebar))",
        workspace: "hsl(var(--workspace))",
      },
      borderRadius: {
        sm: "var(--radius-sm)",
        md: "var(--radius-md)",
        lg: "var(--radius-lg)",
        xl: "var(--radius-xl)",
      },
      boxShadow: {
        panel: "0 1px 2px rgba(17, 24, 39, 0.04)",
        composer: "0 18px 44px rgba(17, 24, 39, 0.10)",
        floating: "0 14px 38px -10px rgb(15 23 42 / 30%)",
        modal: "0 24px 60px -14px rgb(15 23 42 / 45%)",
      },
      transitionDuration: {
        150: "var(--transition-fast)",
        180: "var(--transition-normal)",
      },
      transitionTimingFunction: {
        "out-quart": "var(--ease-out-quart)",
      },
      zIndex: {
        drawer: "30",
        popover: "40",
        modal: "60",
        toast: "70",
        tooltip: "90",
      },
    },
  },
  plugins: [],
} satisfies Config;
