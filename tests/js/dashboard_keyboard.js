// Runs the real static/app.js against a stub DOM and prints how its controls
// answer to the keyboard. No build, no network: `node tests/js/dashboard_keyboard.js`.
// Prints one JSON object; tests/test_dashboard_keyboard.py asserts on it.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const src = fs.readFileSync(path.resolve(__dirname, '..', '..', 'claude_unlimited', 'static', 'app.js'), 'utf8');

const listeners = {};   // what app.js puts on `document`
const byId = {};
class Element {
  constructor(tagName = 'DIV', className = '') {
    const classes = new Set(className.split(' ').filter(Boolean));
    Object.assign(this, { tagName, nodeType: 1, attrs: {}, dataset: {}, handlers: {}, items: [], clicks: 0,
      style: { setProperty() {} }, textContent: '', innerHTML: '', value: '', childNodes: [], children: [], attributes: [] });
    this.classList = {
      add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, on) => { (on === undefined ? !classes.has(c) : on) ? classes.add(c) : classes.delete(c); },
    };
  }
  matches(selector) { return selector.split(',').some((s) => this.classList.contains(s.trim().slice(1))); }
  closest(selector) { return this.matches(selector) ? this : null; }
  querySelector() { return new Element(); }
  querySelectorAll() { return this.items; }
  hasAttribute(name) { return name in this.attrs; }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  focus() { document.activeElement = this; }
  click() { this.clicks += 1; }
  appendChild() {} replaceChildren() {} remove() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 0, height: 0 }; }
}
const document = {
  activeElement: null, documentElement: new Element(), body: new Element(),
  getElementById: (id) => (byId[id] = byId[id] || new Element()),
  querySelector: () => new Element(), querySelectorAll: () => [],
  createElement: (tag) => new Element(tag.toUpperCase()),
  addEventListener: (type, handler) => (listeners[type] = listeners[type] || []).push(handler),
};
const sandbox = {
  document, console, Element,
  window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
            innerWidth: 1200, location: { pathname: '/', search: '', href: '' }, history: { pushState() {}, replaceState() {} } },
  navigator: { language: 'en', clipboard: {} }, localStorage: { getItem: () => null, setItem() {} },
  history: { pushState() {}, replaceState() {} }, location: { pathname: '/', search: '', href: '' },
  setInterval() { return 0; }, setTimeout() { return 0; }, clearTimeout() {}, clearInterval() {},
  MutationObserver: class { observe() {} disconnect() {} }, requestAnimationFrame() {}, AbortController, URLSearchParams,
  fetch: async () => ({ ok: false, status: 404, json: async () => ({ error: 'offline' }) }),
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src, sandbox, { filename: 'app.js' });
const run = (code) => vm.runInContext(code, sandbox);

const press = (target, key) => {
  const event = { key, target, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; } };
  (target.handlers.keydown ? [target.handlers.keydown] : listeners.keydown).forEach((handler) => handler(event));
  return event;
};

const out = { interactive: run('INTERACTIVE_SELECTOR').split(',') };

out.controls = {};
for (const [name, tag, className] of [
  ['chip', 'DIV', 'filter-chip on'], ['select', 'DIV', 'select-input'], ['type', 'DIV', 'type-card'],
  ['ticked', 'DIV', 'checkbox on'], ['unticked', 'DIV', 'checkbox'], ['native', 'BUTTON', 'filter-chip']]) {
  const el = new Element(tag, className);
  run('applyA11ySemantics')(el);
  const scrolls = ['Enter', ' '].map((key) => !press(el, key).prevented);
  out.controls[name] = { role: el.getAttribute('role'), tabindex: el.getAttribute('tabindex'),
    checked: el.getAttribute('aria-checked'), clicks: el.clicks, left_to_browser: scrolls };
}

// A redraw: the new markup has to carry the semantics before it is morphed in.
const switchInRow = new Element('DIV', 'toggle off');
document.createElement = () => ({ content: { childNodes: [], querySelectorAll: () => [switchInRow] } });
run('setLiveHtml')(new Element(), '<div class="toggle off"></div>');
out.redrawn = [switchInRow.getAttribute('role'), switchInRow.getAttribute('tabindex'), switchInRow.getAttribute('aria-checked')];

// A popup of three items, the second one selected.
const pop = new Element();
pop.items = [new Element(), new Element('DIV', 'sel'), new Element()];
const anchor = new Element();
let closed = 0;
run('typeof wirePopupKeys === "undefined" ? () => {} : wirePopupKeys')(pop, anchor, () => { closed += 1; });
const place = () => (document.activeElement === anchor ? 'anchor' : pop.items.indexOf(document.activeElement));
out.popup = { opened: place(), steps: [] };
for (const key of ['ArrowDown', 'ArrowDown', 'ArrowUp', 'Home', 'End', 'a', 'Escape', 'Tab']) {
  const event = press(pop, key);
  out.popup.steps.push([key, place(), closed, event.prevented, event.stopped]);
}

console.log(JSON.stringify(out));
