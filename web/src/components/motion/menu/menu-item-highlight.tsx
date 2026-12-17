"use client";

import { cn } from "@/lib/utils";

/** The row shape every menu item shares. Menus add their own gap and states. */
export const MENU_ITEM_CLASS =
  "relative isolate flex min-h-9 w-full select-none items-center rounded-xl px-3 py-1.5 text-left text-sm outline-none";

export interface MenuItemHighlightProps {
  tone?: "default" | "destructive";
}

/** The highlight behind the active row. Render it only inside the active row. */
export function MenuItemHighlight({ tone = "default" }: MenuItemHighlightProps) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "absolute inset-0 -z-10 rounded-[inherit] transition-colors duration-150",
        tone === "destructive" ? "bg-destructive/10" : "bg-muted",
      )}
    />
  );
}
