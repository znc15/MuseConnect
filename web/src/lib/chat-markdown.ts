/** Repair an otherwise unclosed fence followed by the closing quote of a
 * pasted message. This keeps the quote's continuation out of the code block. */
export function normalizeChatMarkdown(source: string) {
  const lines = source.split(/\r?\n/);
  let fence: { marker: string; quotedClose?: { index: number; close: string; prose: string } } | undefined;

  for (const [index, line] of lines.entries()) {
    const match = /^( {0,3})(`{3,}|~{3,})(.*)$/.exec(line);
    if (!match) continue;
    const [, indent, marker, suffix] = match;
    if (!fence) {
      if (marker[0] !== "`" || !suffix.includes("`")) fence = { marker };
    } else if (marker[0] === fence.marker[0] && marker.length >= fence.marker.length) {
      const trailing = suffix.trimStart();
      if (!trailing) {
        fence = undefined;
      } else if (!fence.quotedClose && /^[」』”’]/.test(trailing)) {
        fence.quotedClose = { index, close: indent + marker, prose: trailing };
      }
    }
  }

  const repair = fence?.quotedClose;
  if (!repair) return source;
  lines.splice(repair.index, 1, repair.close, "", repair.prose);
  return lines.join("\n");
}
