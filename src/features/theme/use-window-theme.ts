import { useLayoutEffect, useState } from "react";
import { useThemeCustomization } from "../../hooks/use-theme-customization";
import { loadThemePreference, THEME_STORAGE_KEY } from "../../lib/app-preferences";
import { isTauriRuntime } from "../../lib/app-runtime";
import { resolveComputerUseAppearance } from "../../lib/computer-use-visuals";
import { syncThemeAppearance } from "../../lib/theme-background";

export function useWindowTheme() {
  const [theme, setTheme] = useState(loadThemePreference);
  // Apply palette variables before reading the resolved colors for the native window.
  const customization = useThemeCustomization();

  useLayoutEffect(() => {
    const isDark = theme === "dark";
    document.documentElement.classList.toggle("dark", isDark);
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    document.body.style.colorScheme = theme;
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // Ignore blocked storage; the in-memory theme still works for this run.
    }
  }, [theme]);

  const { palette, accentColor, surfaceColor } = customization.themeCustomization;
  useLayoutEffect(() => {
    if (!isTauriRuntime()) return;
    void syncThemeAppearance(resolveComputerUseAppearance(theme, palette)).catch((error) => {
      console.warn("Could not sync native theme appearance", error);
    });
  }, [theme, palette, accentColor, surfaceColor]);

  return {
    ...customization,
    theme,
    toggleTheme: () => setTheme(current => current === "dark" ? "light" : "dark"),
  };
}
