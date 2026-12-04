/**
 * User-Agent for Node `fetch` only.
 *
 * Do not claim Chrome here: Node's TLS fingerprint is not Chrome, and CDNs
 * like SiteGround return 403 when a Chrome UA is paired with non-Chrome TLS.
 * The Puppeteer path uses the launched browser's real Chrome identity instead.
 */
export const HTTP_FETCH_USER_AGENT =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15";

export const CHROME_LAUNCH_ARGS = [
  "--no-sandbox",
  "--disable-setuid-sandbox",
  // Critical in Docker: default /dev/shm is 64MB and Chrome tabs die silently.
  "--disable-dev-shm-usage",
  "--disable-gpu",
  "--no-zygote",
  "--disable-extensions",
  "--disable-background-networking",
  "--disable-default-apps",
  "--disable-sync",
  "--disable-translate",
  "--metrics-recording-only",
  "--mute-audio",
  "--no-first-run",
  "--safebrowsing-disable-auto-update",
  "--font-render-hinting=none",
];

export const contentTypeBase = (contentType) =>
  String(contentType || "")
    .split(";", 1)[0]
    .trim()
    .toLowerCase();

export const isHtmlContentType = (contentType) => {
  const type = contentTypeBase(contentType);
  return type === "text/html" || type === "application/xhtml+xml";
};

export const isPlainTextContentType = (contentType) => {
  const type = contentTypeBase(contentType);
  return (
    (type.startsWith("text/") && type !== "text/html") ||
    type === "application/json" ||
    type === "application/xml" ||
    type === "application/javascript" ||
    type === "application/yaml" ||
    type === "application/x-yaml" ||
    type === "application/toml" ||
    type.endsWith("+json") ||
    type.endsWith("+xml")
  );
};

export const filenameFromUrl = (urlString) => {
  try {
    const pathname = new URL(urlString).pathname;
    const name = decodeURIComponent(pathname.split("/").filter(Boolean).pop() || "");
    return name || "file";
  } catch {
    return "file";
  }
};

const titleFromHtml = (html) => {
  const match = String(html || "").match(/<title[^>]*>([^<]*)<\/title>/i);
  return match ? String(match[1] || "").trim() : "";
};

const looksLikeHtml = (body) => /<html[\s>]|<body[\s>]|<div[\s>]|<p[\s>]/i.test(body);

const DEFAULT_FETCH_HEADERS = {
  "User-Agent": HTTP_FETCH_USER_AGENT,
  "Accept-Language": "en-US,en;q=0.9",
  // Prefer markdown: sites built for AI readers serve it via content negotiation.
  Accept:
    "text/markdown,text/html;q=0.9,application/xhtml+xml;q=0.9,text/plain;q=0.8,application/xml;q=0.7,*/*;q=0.5",
};

export const isMarkdownContentType = (contentType) => {
  const type = contentTypeBase(contentType);
  return type === "text/markdown" || type === "text/x-markdown";
};

const markdownTitle = (markdown) => {
  const match = String(markdown || "").match(/^#\s+(.+)$/m);
  return match ? match[1].trim() : "";
};

const attrValue = (tag, name) => {
  const match = tag.match(new RegExp(`\\s${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, "i"));
  return match ? (match[1] ?? match[2] ?? match[3] ?? "").trim() : "";
};

/** `<link rel="alternate" type="text/markdown" href="...">` from the page head. */
export const findMarkdownAlternate = (html, baseUrl) => {
  const tags = String(html || "").match(/<link\b[^>]*>/gi) || [];
  for (const tag of tags) {
    const rel = attrValue(tag, "rel").toLowerCase().split(/\s+/);
    if (!rel.includes("alternate")) continue;
    if (!isMarkdownContentType(attrValue(tag, "type"))) continue;
    const href = attrValue(tag, "href");
    if (!href) continue;
    try {
      return new URL(href.replace(/&amp;/g, "&"), baseUrl).href;
    } catch {
      // ignore malformed href
    }
  }
  return null;
};

const isRootPath = (urlString) => {
  try {
    const { pathname, search } = new URL(urlString);
    return (pathname === "/" || pathname === "") && !search;
  } catch {
    return false;
  }
};

const asMarkdownResult = (doc, textLimit) => {
  let markdown = String(doc.body || "");
  if (!markdown.trim()) return null;
  if (textLimit && markdown.length > textLimit) markdown = markdown.slice(0, textLimit);
  return {
    finalUrl: doc.finalUrl,
    title: markdownTitle(markdown) || filenameFromUrl(doc.finalUrl),
    markdown,
  };
};

/**
 * Find a markdown version of an already-fetched page, so it is passed through
 * as-is instead of being re-rendered and re-converted:
 * 1. the response itself is markdown (Accept: text/markdown honoured),
 * 2. the HTML advertises <link rel="alternate" type="text/markdown">,
 * 3. for a site root, /llms.txt.
 */
export const resolveMarkdownVersion = async (
  doc,
  { validateUrl, timeoutMs = 8000, textLimit } = {},
) => {
  if (!doc?.body) return null;
  if (isMarkdownContentType(doc.contentType)) {
    return asMarkdownResult(doc, textLimit);
  }
  if (!isHtmlContentType(doc.contentType) && !looksLikeHtml(doc.body)) return null;

  const candidates = [];
  const alternate = findMarkdownAlternate(doc.body, doc.finalUrl);
  if (alternate && alternate !== doc.finalUrl) candidates.push(alternate);
  if (isRootPath(doc.finalUrl)) {
    candidates.push(new URL("/llms.txt", doc.finalUrl).href);
  }
  for (const candidate of candidates) {
    try {
      const alt = await fetchDocument(candidate, { validateUrl, timeoutMs });
      const usable =
        isMarkdownContentType(alt.contentType) ||
        (isPlainTextContentType(alt.contentType) && !looksLikeHtml(alt.body));
      if (!usable) continue;
      const result = asMarkdownResult(alt, textLimit);
      if (result) {
        if (!markdownTitle(result.markdown) && doc.title) result.title = doc.title;
        return result;
      }
    } catch {
      // try next candidate
    }
  }
  return null;
};

/**
 * Fetch a URL once. Caller decides whether to render with a browser or convert
 * the body directly based on content-type / body shape.
 *
 * Redirects are followed manually so each hop can be SSRF-checked via validateUrl.
 */
export const fetchDocument = async (
  urlString,
  { timeoutMs = 20000, validateUrl, maxRedirects = 10 } = {},
) => {
  let currentUrl = urlString;
  for (let hop = 0; hop <= maxRedirects; hop += 1) {
    if (typeof validateUrl === "function") {
      const ok = await validateUrl(currentUrl);
      if (!ok) {
        throw new Error(`Invalid or private URL: ${currentUrl}`);
      }
    }

    const response = await fetch(currentUrl, {
      redirect: "manual",
      headers: DEFAULT_FETCH_HEADERS,
      signal: AbortSignal.timeout(timeoutMs),
    });

    if ([301, 302, 303, 307, 308].includes(response.status)) {
      const location = response.headers.get("location");
      if (!location) {
        throw new Error(`Redirect missing Location for ${currentUrl}`);
      }
      currentUrl = new URL(location, currentUrl).href;
      // Drain body so the connection can be reused / closed cleanly.
      try {
        await response.arrayBuffer();
      } catch {
        // ignore
      }
      continue;
    }

    if (!response.ok) {
      throw new Error(`HTTP fetch failed (${response.status}) for ${currentUrl}`);
    }
    const finalUrl = response.url || currentUrl;
    if (typeof validateUrl === "function") {
      const ok = await validateUrl(finalUrl);
      if (!ok) {
        throw new Error(`Invalid or private URL: ${finalUrl}`);
      }
    }
    const contentType = response.headers.get("content-type") || "";
    const body = await response.text();
    if (!String(body || "").trim()) {
      throw new Error(`HTTP fetch returned empty body for ${finalUrl}`);
    }
    return {
      finalUrl,
      contentType,
      body,
      title:
        (isMarkdownContentType(contentType) ? markdownTitle(body) : titleFromHtml(body)) ||
        filenameFromUrl(finalUrl),
    };
  }
  throw new Error(`Too many redirects for ${urlString}`);
};

export const isDirectTextDocument = (doc) => {
  if (!doc) return false;
  if (isPlainTextContentType(doc.contentType)) return true;
  if (isHtmlContentType(doc.contentType)) return false;
  // Some hosts omit/mislabel content-type for raw files.
  return !looksLikeHtml(doc.body);
};

/**
 * Convert an already-fetched document into markdown when a browser is not needed
 * (plain text) or as a fallback for static HTML.
 */
export const documentToMarkdown = (doc, { textLimit, toMarkdown } = {}) => {
  if (!doc?.body) return null;

  if (isDirectTextDocument(doc)) {
    let markdown = String(doc.body);
    if (textLimit && markdown.length > textLimit) {
      markdown = markdown.slice(0, textLimit);
    }
    return {
      finalUrl: doc.finalUrl,
      title: doc.title || filenameFromUrl(doc.finalUrl),
      markdown,
    };
  }

  if (!looksLikeHtml(doc.body) && !isHtmlContentType(doc.contentType)) {
    return null;
  }
  if (typeof toMarkdown !== "function") {
    return null;
  }
  let markdown = toMarkdown(doc.body, doc.finalUrl);
  if (!String(markdown || "").trim()) {
    return null;
  }
  if (textLimit && markdown.length > textLimit) {
    markdown = markdown.slice(0, textLimit);
  }
  return {
    finalUrl: doc.finalUrl,
    title: doc.title || filenameFromUrl(doc.finalUrl),
    markdown,
  };
};
