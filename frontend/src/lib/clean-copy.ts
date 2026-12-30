/**
 * Browsers inline computed styles (theme background, font color, font family) into the
 * HTML they put on the clipboard. Replace it with bare semantic markup so headings, lists,
 * links, tables etc. survive a paste, but the app's theme does not.
 */

const HEADING_TAGS = new Set(["H1", "H2", "H3", "H4", "H5", "H6"])
const INLINE_TAGS = new Set([
  "A", "B", "STRONG", "I", "EM", "U", "S", "DEL", "CODE", "KBD", "SUB", "SUP", "MARK",
])
const LIST_AND_TABLE_TAGS = new Set(["UL", "OL", "TABLE", "THEAD", "TBODY", "TFOOT", "TR"])
const KEPT_TAGS = new Set([
  ...HEADING_TAGS,
  ...INLINE_TAGS,
  ...LIST_AND_TABLE_TAGS,
  "P", "DIV", "BLOCKQUOTE", "PRE", "LI", "TH", "TD",
])
const BLOCK_SELECTOR = "p, div, h1, h2, h3, h4, h5, h6, ul, ol, table, pre, blockquote, hr"
const SKIPPED_TAGS = new Set([
  "BUTTON", "SVG", "SCRIPT", "STYLE", "TEMPLATE", "TEXTAREA", "SELECT", "CANVAS", "IFRAME",
])

const createCleanElement = (source: Element, range: Range): HTMLElement => {
  const clean = document.createElement(source.tagName)
  if (source instanceof HTMLAnchorElement && /^(https?|mailto|tel):/i.test(source.href)) {
    clean.setAttribute("href", source.href)
  }
  if (source instanceof HTMLTableCellElement) {
    if (source.colSpan > 1) clean.setAttribute("colspan", String(source.colSpan))
    if (source.rowSpan > 1) clean.setAttribute("rowspan", String(source.rowSpan))
  }
  if (source instanceof HTMLOListElement) {
    // Keep the visible numbering when the selection starts mid-list.
    const items = [...source.children].filter((child) => child.tagName === "LI")
    const skipped = items.findIndex((item) => range.intersectsNode(item))
    const start = source.start + Math.max(skipped, 0)
    if (start !== 1) clean.setAttribute("start", String(start))
  }
  return clean
}

const appendText = (node: Text, range: Range, parent: Node) => {
  const start = node === range.startContainer ? range.startOffset : 0
  const end = node === range.endContainer ? range.endOffset : node.length
  const text = node.data.slice(start, end)
  if (!text) return

  const whiteSpace = node.parentElement ? getComputedStyle(node.parentElement).whiteSpace : ""
  const preservesBreaks = /^(pre|break-spaces)/.test(whiteSpace)
  if (!preservesBreaks || node.parentElement?.closest("pre, code")) {
    parent.appendChild(document.createTextNode(text))
    return
  }
  // The pasted markup has no `white-space: pre-wrap`, so spell the line breaks out.
  text.split("\n").forEach((line, index) => {
    if (index > 0) parent.appendChild(document.createElement("br"))
    if (line) parent.appendChild(document.createTextNode(line))
  })
}

const unwrap = (element: Element): DocumentFragment => {
  const fragment = document.createDocumentFragment()
  fragment.append(...element.childNodes)
  return fragment
}

const appendCleanNode = (node: Node, range: Range, parent: Node) => {
  if (!range.intersectsNode(node)) return
  if (node instanceof Text) {
    appendText(node, range, parent)
    return
  }
  if (!(node instanceof Element) || SKIPPED_TAGS.has(node.tagName.toUpperCase())) return

  const style = getComputedStyle(node)
  if (
    style.display === "none" ||
    style.visibility === "hidden" ||
    style.userSelect === "none" ||
    style.webkitUserSelect === "none"
  ) {
    return
  }

  if (node.classList.contains("katex")) {
    // KaTeX renders every formula twice (MathML + styled spans); its TeX source is unambiguous.
    const tex = node.querySelector('annotation[encoding="application/x-tex"]')?.textContent
    parent.appendChild(document.createTextNode(tex ?? node.textContent ?? ""))
    return
  }
  if (node instanceof HTMLBRElement || node instanceof HTMLHRElement) {
    parent.appendChild(document.createElement(node.tagName))
    return
  }
  if (node instanceof HTMLImageElement) {
    // blob: URLs mean nothing outside this tab.
    if (!/^(https?|data):/i.test(node.src)) return
    const image = document.createElement("img")
    image.setAttribute("src", node.src)
    if (node.alt) image.setAttribute("alt", node.alt)
    parent.appendChild(image)
    return
  }
  if (node instanceof HTMLInputElement) {
    if (node.type === "checkbox") {
      parent.appendChild(document.createTextNode(node.checked ? "☑" : "☐"))
    }
    return
  }

  const isClosedDetails = node instanceof HTMLDetailsElement && !node.open
  const target = KEPT_TAGS.has(node.tagName) ? createCleanElement(node, range) : null
  for (const child of node.childNodes) {
    if (isClosedDetails && child.nodeName !== "SUMMARY") continue
    appendCleanNode(child, range, target ?? parent)
  }
  if (!target) return

  // A selection often ends at offset 0 of the next block; don't paste that as an empty block.
  const isCell = node instanceof HTMLTableCellElement
  if (!isCell && !target.textContent?.trim() && !target.querySelector("img, hr, br")) {
    if (target.textContent) parent.appendChild(document.createTextNode(target.textContent))
    return
  }
  // Layout wrappers around real blocks carry no meaning; a leaf div still separates lines.
  if (
    node.tagName === "DIV" &&
    (node.closest("pre") || target.querySelector(BLOCK_SELECTOR))
  ) {
    parent.appendChild(unwrap(target))
    return
  }
  // Highlighted code blocks are <div><code>; without <pre> their line breaks would collapse.
  if (node.tagName === "CODE" && !node.closest("pre") && target.textContent?.includes("\n")) {
    const pre = document.createElement("pre")
    pre.appendChild(target)
    parent.appendChild(pre)
    return
  }
  parent.appendChild(target)
}

const wrapInAncestors = (content: DocumentFragment, range: Range): Node => {
  let result: Node = content
  const common = range.commonAncestorContainer
  let ancestor = common instanceof Element ? common : common.parentElement
  // Rows need their table and items their list, but text inside one cell/item stands alone.
  let needsStructure = true
  for (; ancestor; ancestor = ancestor.parentElement) {
    const tag = ancestor.tagName
    const isStructural = LIST_AND_TABLE_TAGS.has(tag)
    if (!isStructural) needsStructure = false
    const isWholeHeading =
      HEADING_TAGS.has(tag) && range.toString().trim() === ancestor.textContent?.trim()
    const isPreformatted =
      /\n/.test(range.toString()) &&
      (tag === "PRE" || (tag === "CODE" && !ancestor.closest("pre")))
    if (
      INLINE_TAGS.has(tag) ||
      isWholeHeading ||
      isPreformatted ||
      (isStructural && needsStructure)
    ) {
      const wrapper = createCleanElement(ancestor, range)
      wrapper.appendChild(result)
      result = wrapper
    }
    if (isPreformatted && tag === "CODE") {
      const pre = document.createElement("pre")
      pre.appendChild(result)
      result = pre
    }
    if (tag === "TABLE" || tag === "UL" || tag === "OL") needsStructure = false
  }
  return result
}

const rangeToCleanHtml = (range: Range): string => {
  const content = document.createDocumentFragment()
  const common = range.commonAncestorContainer
  if (common instanceof Text) {
    appendText(common, range, content)
  } else {
    for (const child of common.childNodes) appendCleanNode(child, range, content)
  }
  const container = document.createElement("div")
  container.appendChild(wrapInAncestors(content, range))
  return container.innerHTML
}

const isEditable = (node: Node | null): boolean => {
  const element = node instanceof Element ? node : node?.parentElement
  return (
    element instanceof HTMLInputElement ||
    element instanceof HTMLTextAreaElement ||
    (element instanceof HTMLElement && element.isContentEditable)
  )
}

const handleCopy = (event: ClipboardEvent) => {
  // Editors and inputs (composer, cowork, CodeMirror) own their clipboard format.
  if (event.defaultPrevented || !event.clipboardData || isEditable(event.target as Node)) return
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || isEditable(selection.anchorNode)) return

  let html = ""
  for (let index = 0; index < selection.rangeCount; index += 1) {
    html += rangeToCleanHtml(selection.getRangeAt(index))
  }
  const text = selection.toString()
  if (!html || !text) return
  event.clipboardData.setData("text/html", html)
  event.clipboardData.setData("text/plain", text)
  event.preventDefault()
}

export const installCleanCopy = () => {
  document.addEventListener("copy", handleCopy)
}
