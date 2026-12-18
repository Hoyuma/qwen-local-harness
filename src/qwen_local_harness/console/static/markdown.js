import { marked } from "./marked.js";

// Model output is untrusted. Build only an allowlisted DOM; never insert its HTML into the page.
const allowed = new Set(["P", "BR", "HR", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE", "UL", "OL", "LI", "PRE", "CODE", "STRONG", "EM", "DEL", "A", "TABLE", "THEAD", "TBODY", "TR", "TH", "TD"]);
const escapeHtml = s => s.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const renderer = {
  html({text}) { return escapeHtml(text); },
  image({text}) { return escapeHtml(text || ""); }
};

marked.use({renderer});

export function renderMarkdown(source) {
  const container = document.createElement("div");
  container.className = "markdown";
  const parsed = new DOMParser().parseFromString(marked.parse(source, {gfm: true, breaks: true}), "text/html");
  function copy(node, parent) {
    if (node.nodeType === Node.TEXT_NODE) { parent.append(document.createTextNode(node.data)); return; }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (!allowed.has(node.tagName)) { for (const child of node.childNodes) copy(child, parent); return; }
    const element = document.createElement(node.tagName.toLowerCase());
    if (node.tagName === "A") {
      const href = node.getAttribute("href") || "";
      try {
        const url = new URL(href);
        if (["http:", "https:", "mailto:"].includes(url.protocol)) {
          element.href = url.href;
          element.target = "_blank";
          element.rel = "noopener noreferrer";
        }
      } catch { /* Relative and malformed URLs are shown without a link. */ }
    }
    if (node.tagName === "OL" && /^\d+$/.test(node.getAttribute("start") || "")) element.start = Number(node.getAttribute("start"));
    for (const child of node.childNodes) copy(child, element);
    parent.append(element);
  }
  for (const child of parsed.body.childNodes) copy(child, container);
  return container;
}
