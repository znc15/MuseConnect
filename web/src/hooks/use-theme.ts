import { useLayoutEffect, useState } from "react";

export type Theme = "system" | "light" | "dark";
const key = "muse_connect_theme";

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(() => {
    const saved = localStorage.getItem(key);
    return saved === "light" || saved === "dark" ? saved : "system";
  });

  useLayoutEffect(() => {
    const scheme = matchMedia("(prefers-color-scheme: dark)");
    const apply = () => document.documentElement.classList.toggle("dark", theme === "dark" || theme === "system" && scheme.matches);
    apply();
    scheme.addEventListener("change", apply);
    return () => scheme.removeEventListener("change", apply);
  }, [theme]);

  return {
    theme,
    setTheme: (next: Theme) => {
      localStorage.setItem(key, next);
      setTheme(next);
    },
  };
}
