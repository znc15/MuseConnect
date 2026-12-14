import { useLayoutEffect, useState } from "react";
import { defaultPalette, palettes, type Palette } from "@/lib/themes";

export type Theme = "system" | "light" | "dark";
const themeKey = "muse_connect_theme";
const paletteKey = "muse_connect_palette";

function readPreference(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function savePreference(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Storage may be blocked. Keep the selection for this session.
  }
}

export function useTheme() {
  const [theme, updateTheme] = useState<Theme>(() => {
    const saved = readPreference(themeKey);
    return saved === "light" || saved === "dark" ? saved : "system";
  });
  const [palette, updatePalette] = useState<Palette>(() => {
    const saved = readPreference(paletteKey);
    return palettes.find(({ id }) => id === saved)?.id ?? defaultPalette;
  });
  const [scheme] = useState(() => matchMedia("(prefers-color-scheme: dark)"));
  const [systemDark, setSystemDark] = useState(scheme.matches);
  const resolvedTheme = theme === "system" ? (systemDark ? "dark" : "light") : theme;

  useLayoutEffect(() => {
    const onChange = () => setSystemDark(scheme.matches);
    scheme.addEventListener("change", onChange);
    return () => scheme.removeEventListener("change", onChange);
  }, [scheme]);

  useLayoutEffect(() => {
    const root = document.documentElement;
    root.classList.toggle("dark", resolvedTheme === "dark");
    root.dataset.theme = palette;
    root.style.colorScheme = resolvedTheme;
  }, [resolvedTheme, palette]);

  function setTheme(next: Theme) {
    updateTheme(next);
    savePreference(themeKey, next);
  }

  function setPalette(next: Palette) {
    updatePalette(next);
    savePreference(paletteKey, next);
  }

  return {
    theme, setTheme, resolvedTheme,
    toggleDarkMode: () => setTheme(resolvedTheme === "dark" ? "light" : "dark"),
    palette, setPalette,
  };
}
