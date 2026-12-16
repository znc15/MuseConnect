import { useMemo } from "react";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";

export const markdownRemarkPlugins = [remarkGfm];

type MediaUrl = (path: string | null | undefined) => string | undefined;
const componentsCache = new WeakMap<MediaUrl, Components>();

function buildMarkdownComponents(mediaUrl: MediaUrl): Components {
  return {
    a({ href, children }) {
      return <a href={mediaUrl(href) ?? href} target="_blank" rel="noreferrer">{children}</a>;
    },
    img({ src, alt }) {
      const url = mediaUrl(typeof src === "string" ? src : undefined);
      return url ? <img src={url} alt={alt || "图片"} referrerPolicy="no-referrer" /> : alt || null;
    },
    pre({ children }) { return <pre tabIndex={0}>{children}</pre>; },
    table({ children }) { return <div className="markdown-table" tabIndex={0}><table>{children}</table></div>; },
  };
}

export function useMarkdownComponents(mediaUrl: MediaUrl): Components {
  return useMemo(() => {
    const cached = componentsCache.get(mediaUrl);
    if (cached) return cached;
    const built = buildMarkdownComponents(mediaUrl);
    componentsCache.set(mediaUrl, built);
    return built;
  }, [mediaUrl]);
}
