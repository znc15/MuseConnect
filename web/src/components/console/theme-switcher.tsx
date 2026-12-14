import { Check, Monitor, Moon, Palette, Sun } from "lucide-react";
import { Popover, RadioGroup } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import type { useTheme } from "@/hooks/use-theme";
import { palettes } from "@/lib/themes";

const modes = [
  { id: "light", label: "亮色", icon: Sun },
  { id: "dark", label: "深色", icon: Moon },
  { id: "system", label: "跟随系统", icon: Monitor },
] as const;

export function ThemeSwitcher({
  theme, setTheme, resolvedTheme, toggleDarkMode, palette, setPalette,
}: ReturnType<typeof useTheme>) {
  const dark = resolvedTheme === "dark";
  const toggleLabel = dark ? "切换到亮色" : "切换到深色";
  const ToggleIcon = dark ? Sun : Moon;

  return (
    <div className="theme-switcher">
      <Button variant="ghost" size="icon" title={toggleLabel} aria-label={toggleLabel} onClick={toggleDarkMode}>
        <ToggleIcon size={17} aria-hidden="true" />
      </Button>
      <Popover.Root>
        <Popover.Trigger asChild>
          <Button variant="ghost" size="icon" title="外观设置" aria-label="外观设置">
            <Palette size={17} aria-hidden="true" />
          </Button>
        </Popover.Trigger>
        <Popover.Portal>
          <Popover.Content className="theme-popover menu-surface" aria-label="外观设置" align="end" sideOffset={8} collisionPadding={10}>
            <RadioGroup.Root className="theme-modes" aria-label="显示模式" value={theme} onValueChange={setTheme}>
              {modes.map(({ id, label, icon: Icon }) => (
                <RadioGroup.Item key={id} value={id}>
                  <Icon size={15} aria-hidden="true" />{label}
                </RadioGroup.Item>
              ))}
            </RadioGroup.Root>
            <RadioGroup.Root className="theme-palettes" aria-label="主题配色" value={palette} onValueChange={setPalette}>
              {palettes.map(({ id, name, accent, neutral }) => (
                <RadioGroup.Item key={id} value={id}>
                  <span className="theme-swatch" aria-hidden="true"
                    style={{ background: `linear-gradient(135deg, var(--${accent}-9) 50%, var(--${neutral}-6) 50%)` }} />
                  {name}
                  <RadioGroup.Indicator><Check size={14} strokeWidth={2.5} aria-hidden="true" /></RadioGroup.Indicator>
                </RadioGroup.Item>
              ))}
            </RadioGroup.Root>
          </Popover.Content>
        </Popover.Portal>
      </Popover.Root>
    </div>
  );
}
