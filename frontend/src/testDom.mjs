// Just enough of a browser page for React to draw on and for a test to press buttons. Only for
// tests (press.*.test.mjs). Install it before React's DOM part is loaded.
class Node {
  constructor(type, doc) { this.nodeType = type; this.ownerDocument = doc; this.childNodes = []; this.parentNode = null; this.on = {}; }
  get firstChild() { return this.childNodes[0] ?? null; }
  get lastChild() { return this.childNodes.at(-1) ?? null; }
  get nextSibling() { const all = this.parentNode?.childNodes; return all?.[all.indexOf(this) + 1] ?? null; }
  removeChild(c) { this.childNodes.splice(this.childNodes.indexOf(c), 1); c.parentNode = null; return c; }
  insertBefore(c, before) {
    c.parentNode?.removeChild(c);
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, c);
    c.parentNode = this;
    return c;
  }
  appendChild(c) { return this.insertBefore(c, null); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  addEventListener(type, fn, options) { (this.on[type] ??= []).push({ fn, capture: options === true || Boolean(options?.capture) }); }
  removeEventListener(type, fn) { this.on[type] = (this.on[type] || []).filter((x) => x.fn !== fn); }
  get textContent() { return this.nodeType === 3 ? this.data : this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) {
    this.childNodes = [];
    if (v !== "") this.appendChild(this.ownerDocument.createTextNode(String(v)));
  }
  get nodeValue() { return this.data ?? null; }
  set nodeValue(v) { this.data = String(v); }
}
class Element extends Node {
  constructor(tag, doc) {
    super(1, doc);
    Object.assign(this, { nodeName: tag.toUpperCase(), tagName: tag.toUpperCase(), localName: tag, namespaceURI: "http://www.w3.org/1999/xhtml", attributes: {} });
    this.style = { setProperty(k, v) { this[k] = v; } };
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  setAttributeNS(_, k, v) { this.setAttribute(k, v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  hasAttribute(k) { return k in this.attributes; }
  removeAttribute(k) { delete this.attributes[k]; }
  scrollIntoView() {}
  querySelector() { return null; }
  focus() {}
  get disabled() { return "disabled" in this.attributes; }
  all(match) { return this.childNodes.flatMap((c) => (c.nodeType === 1 ? [...(match(c) ? [c] : []), ...c.all(match)] : [])); }
}

export function installDom() {
  const doc = new Node(9, null);
  Object.assign(doc, {
    ownerDocument: null, nodeName: "#document", hidden: false, title: "", fullscreenEnabled: false,
    createElement: (tag) => new Element(tag, doc), createElementNS: (_, tag) => new Element(tag, doc),
    createTextNode: (data) => Object.assign(new Node(3, doc), { data: String(data), nodeName: "#text" }),
    createComment: (data) => Object.assign(new Node(8, doc), { data }),
  });
  doc.documentElement = doc.appendChild(doc.createElement("html"));
  doc.body = doc.documentElement.appendChild(doc.createElement("body"));
  doc.activeElement = doc.body;
  const events = new Node(0, doc);
  const win = {
    document: doc, HTMLIFrameElement: class {}, location: { href: "http://page.test/", search: "" }, scrollTo() {},
    history: { state: null, replaceState() {} }, setTimeout, clearTimeout, setInterval, clearInterval,
    addEventListener: events.addEventListener.bind(events), removeEventListener: events.removeEventListener.bind(events), getSelection: () => null,
  };
  doc.defaultView = win;
  Object.assign(globalThis, { window: win, document: doc, HTMLIFrameElement: win.HTMLIFrameElement, Element, IS_REACT_ACT_ENVIRONMENT: true });
  return doc;
}

// A press as a person makes it: a disabled button does nothing.
export function press(button) {
  if (button.disabled) return false;
  const path = [];
  for (let n = button; n; n = n.parentNode) path.push(n);
  const event = { type: "click", target: button, bubbles: true, cancelable: true, button: 0, timeStamp: Date.now(), defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; } };
  for (const capture of [true, false]) for (const n of capture ? [...path].reverse() : path) {
    if (event.stopped) break;
    for (const x of [...(n.on.click || [])]) if (x.capture === capture) x.fn.call(n, event);
  }
  return true;
}
