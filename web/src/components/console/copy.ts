import type { Notify } from "./primitives";

export async function copyText(value: string, title: string, notify: Notify) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(value);
    } else {
      // Self-hosted consoles can be opened over plain HTTP on a LAN.
      const active = document.activeElement;
      const buffer = document.createElement("textarea");
      buffer.className = "console-copy-buffer";
      buffer.readOnly = true;
      buffer.value = value;
      document.body.append(buffer);
      try {
        buffer.focus({ preventScroll: true });
        buffer.select();
        if (!document.execCommand("copy")) throw new Error("Clipboard unavailable");
      } finally {
        buffer.remove();
        if (active instanceof HTMLElement) active.focus({ preventScroll: true });
      }
    }
    notify({ title, status: "success" });
    return true;
  } catch {
    notify({ title: "复制失败", description: "请检查浏览器的剪贴板权限后重试。", status: "error" });
    return false;
  }
}
