export const SCREEN_WIDTH = 1024;
export const SCREEN_HEIGHT = 768;

export interface ScreenRect { left: number; top: number; width: number; height: number }
export interface ScreenPoint { x: number; y: number }

/** Map pointer client coordinates onto the headless viewport behind the frame. */
export function screenPoint(
  clientX: number, clientY: number, rect: ScreenRect,
  width = SCREEN_WIDTH, height = SCREEN_HEIGHT,
): ScreenPoint {
  const scaleX = rect.width > 0 ? rect.width : 1;
  const scaleY = rect.height > 0 ? rect.height : 1;
  const x = Math.round((clientX - rect.left) * width / scaleX);
  const y = Math.round((clientY - rect.top) * height / scaleY);
  return {
    x: Math.min(width, Math.max(0, x)),
    y: Math.min(height, Math.max(0, y)),
  };
}

export interface ModifierState { altKey: boolean; ctrlKey: boolean; metaKey: boolean; shiftKey: boolean }

/** CDP modifiers bitmask: Alt=1, Ctrl=2, Meta=4, Shift=8. */
export function modifierMask(event: ModifierState): number {
  return (event.altKey ? 1 : 0) | (event.ctrlKey ? 2 : 0)
    | (event.metaKey ? 4 : 0) | (event.shiftKey ? 8 : 0);
}

const virtualKeyCodes: Record<string, number> = {
  Enter: 13, Backspace: 8, Tab: 9, Escape: 27, Delete: 46, Home: 36, End: 35,
  PageUp: 33, PageDown: 34, ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40,
  " ": 32, Shift: 16, Control: 17, Alt: 18, Meta: 91,
};

export interface KeyLike extends ModifierState {
  key: string;
  code?: string;
  keyCode?: number;
  isComposing?: boolean;
}

/** Ctrl+V / Cmd+V must reach the browser so its native paste event fires. */
export function isPasteShortcut(event: ModifierState & { key: string }): boolean {
  return (event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "v";
}

const ignoredKeys: Record<string, true> = {
  Unidentified: true, Dead: true, Process: true, Composition: true,
};

function keyText(event: KeyLike, action: "down" | "up") {
  if (action !== "down" || event.ctrlKey || event.metaKey || event.altKey) return undefined;
  if (event.key === "Enter") return "\r";
  return event.key.length === 1 ? event.key : undefined;
}

/** Build the `key` message understood by CdpDisplay, including Enter submission text. */
export function keyMessage(event: KeyLike, action: "down" | "up") {
  if (!event.key || Object.hasOwn(ignoredKeys, event.key) || event.isComposing) return undefined;
  const code = event.code || (event.key === " " ? "Space" : event.key);
  const virtual = virtualKeyCodes[event.key]
    ?? (Number.isInteger(event.keyCode) && (event.keyCode ?? 0) > 0 ? event.keyCode : undefined);
  const text = keyText(event, action);
  return {
    type: "key" as const,
    action,
    key: event.key,
    code,
    ...(virtual === undefined ? {} : { windowsVirtualKeyCode: virtual }),
    modifiers: modifierMask(event),
    ...(text === undefined ? {} : { text }),
  };
}

/** Text is inserted as a whole so IME and phone keyboards need no key mapping. */
export function textMessage(text: string) {
  if (!text || text.length > 2048 || text.includes("\u0000")) return undefined;
  return { type: "text" as const, text };
}
