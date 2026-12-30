// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
// Runs in an isolated world: the page cannot see or change any of this.
(() => {
  if (globalThis.sassy) return;
  const refs = new Map();
  const known = new WeakMap();
  let next = 1;

  const ref = (el) => {
    let id = known.get(el);
    if (!id) { id = "e" + next++; known.set(el, id); refs.set(id, new WeakRef(el)); }
    return id;
  };
  const get = (id) => {
    const el = refs.get(id)?.deref();
    if (!el || !el.isConnected) throw new Error(`stale: ${id} is no longer on the page, take a new snapshot`);
    return el;
  };
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  // One control must not fill the snapshot: a page decides how long these are.
  const cut = (s, n) => (s.length > n ? s.slice(0, n) + "\u2026" : s);

  // Position in the top window, through any same-origin frames.
  const box = (el) => {
    const r = el.getBoundingClientRect();
    let x = r.left, y = r.top;
    for (let w = el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
      const f = w.frameElement.getBoundingClientRect();
      x += f.left + w.frameElement.clientLeft;
      y += f.top + w.frameElement.clientTop;
    }
    return { x, y, w: r.width, h: r.height };
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    return el.checkVisibility ? el.checkVisibility({ visibilityProperty: true, opacityProperty: true }) : true;
  };

  const INTERACTIVE = "a[href],button,input,select,textarea,summary,option:not(select option)," +
    "[contenteditable=''],[contenteditable=true],[onclick],[tabindex]:not([tabindex='-1'])," +
    "[role=button],[role=link],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=tab]," +
    "[role=option],[role=checkbox],[role=radio],[role=switch],[role=combobox],[role=textbox]," +
    "[role=searchbox],[role=slider],[role=spinbutton],[role=treeitem]";

  const name = (el) => {
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = by.split(/\s+/).map((i) => el.getRootNode().getElementById?.(i)?.textContent).join(" ");
      if (clean(t)) return clean(t);
    }
    const own = el.getAttribute("aria-label") || (el.labels && [...el.labels].map((l) => l.innerText).join(" "));
    return clean(own || (el.matches("input,select,textarea") ? "" : el.innerText)
      || el.getAttribute("placeholder") || el.getAttribute("title") || el.getAttribute("alt")
      || el.querySelector?.("img[alt]")?.alt || el.getAttribute("name"));
  };

  const describe = (el) => {
    const tag = el.tagName.toLowerCase();
    const type = tag === "input" ? el.type : "";
    const out = { ref: ref(el), role: cut(el.getAttribute("role") || (tag === "a" ? "link" : type || tag), 40), name: cut(name(el), 200) };
    if (type === "password") out.value = el.value ? "(set)" : "";
    else if (tag === "select") {
      out.value = cut([...el.selectedOptions].map((o) => clean(o.text)).join(", "), 500);
      out.options = [...el.options].slice(0, 200).map((o) => cut(clean(o.text), 200));
    } else if (type === "checkbox" || type === "radio") out.checked = el.checked;
    else if (el.matches("input:not([type=button],[type=submit],[type=file]),textarea")) out.value = cut(el.value, 2000);
    for (const a of ["checked", "expanded", "selected"]) {
      const v = el.getAttribute("aria-" + a);
      if (v !== null && !(a in out)) out[a] = v;
    }
    if (el.disabled || el.getAttribute("aria-disabled") === "true") out.disabled = true;
    if (tag === "a") out.href = cut(el.href, 500);
    return out;
  };

  const walk = (root, found, notes) => {
    for (const el of root.querySelectorAll("*")) {
      if (el.matches(INTERACTIVE) && (visible(el) || (el.type === "file" && el.tagName === "INPUT"))) found.push(describe(el));
      if (el.shadowRoot) walk(el.shadowRoot, found, notes);
      if (el.tagName === "IFRAME" && visible(el)) {
        let doc = null;
        try { doc = el.contentDocument; } catch { /* cross-origin */ }
        if (doc) walk(doc, found, notes); else notes.push(el.src || "(unnamed)");
      }
    }
  };
  const text = (doc) => {
    let out = doc.body ? doc.body.innerText : "";
    for (const f of doc.querySelectorAll("iframe")) {
      try { if (visible(f) && f.contentDocument) out += "\n" + text(f.contentDocument); } catch { /* cross-origin */ }
    }
    return out;
  };
  const deepest = (x, y) => {
    let doc = document, el = doc.elementFromPoint(x, y);
    for (;;) {
      if (el?.shadowRoot) {
        const inner = el.shadowRoot.elementFromPoint(x, y);
        if (inner && inner !== el) { el = inner; continue; }
      }
      if (el?.tagName === "IFRAME") {
        try {
          const r = el.getBoundingClientRect();
          const d = el.contentDocument;
          if (d) { x -= r.left + el.clientLeft; y -= r.top + el.clientTop; el = d.elementFromPoint(x, y); continue; }
        } catch { /* cross-origin */ }
      }
      return el;
    }
  };
  const composedContains = (a, b) => {
    for (let n = b; n; n = n.parentNode || n.host) if (n === a) return true;
    return false;
  };

  globalThis.sassy = {
    // At most maxText characters and maxElements controls, from the offsets on.
    snapshot(maxText, textOffset, maxElements, elementOffset) {
      const elements = [], unreadable = [];
      walk(document, elements, unreadable);
      const all = text(document);
      return {
        url: location.href, title: cut(document.title, 500),
        text: all.slice(textOffset, textOffset + maxText), text_length: all.length,
        elements: elements.slice(elementOffset, elementOffset + maxElements), element_count: elements.length,
        unreadable: unreadable.slice(0, 50).map((u) => cut(u, 500)),
      };
    },
    hasText(wanted) { return text(document).includes(wanted); },
    // True once the control has left the page or can no longer be seen.
    gone(id) {
      const el = refs.get(id)?.deref();
      return !el || !el.isConnected || !visible(el);
    },
    // Scroll the nearest scrolling area around a control, or the page.
    scroll(id, dx, dy, to) {
      let el = id ? get(id) : null;
      const doc = el ? el.ownerDocument : document;
      const scrolls = (e) => {
        const s = getComputedStyle(e);
        return /auto|scroll|overlay/.test(s.overflowY + s.overflowX)
          && (e.scrollHeight > e.clientHeight || e.scrollWidth > e.clientWidth);
      };
      while (el && !scrolls(el)) el = el.parentElement;
      el = el || doc.scrollingElement || doc.documentElement;
      if (to === "top") el.scrollTo({ top: 0, behavior: "instant" });
      else if (to === "bottom") el.scrollTo({ top: el.scrollHeight, behavior: "instant" });
      else el.scrollBy({ left: dx, top: dy, behavior: "instant" });
      return {
        x: Math.round(el.scrollLeft), y: Math.round(el.scrollTop),
        max_x: Math.max(0, el.scrollWidth - el.clientWidth), max_y: Math.max(0, el.scrollHeight - el.clientHeight),
        of: el === doc.scrollingElement || el === doc.documentElement ? "page" : ref(el),
      };
    },
    // Where to click, after making sure the click would land on this element.
    target(id) {
      const el = get(id);
      if (el.disabled || el.getAttribute("aria-disabled") === "true") throw new Error(`${id} is disabled`);
      el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      const b = box(el);
      if (b.w < 1 || b.h < 1) throw new Error(`${id} is not visible`);
      const x = b.x + b.w / 2, y = b.y + b.h / 2;
      const hit = deepest(x, y);
      const label = el.closest?.("label") || (el.labels && el.labels[0]);
      if (hit && !composedContains(el, hit) && !composedContains(hit, el) && !(label && composedContains(label, hit)))
        throw new Error(`${id} is covered by <${hit.tagName.toLowerCase()}> "${clean(hit.innerText).slice(0, 60)}"`);
      return { x, y, name: name(el) };
    },
    // Focus and select what is there, so typed text replaces it.
    focus(id, secret) {
      const el = get(id);
      if (el.tagName === "INPUT" && el.type === "password" && !secret)
        throw new Error(`${id} is a password field: pass the value as "secret" so it stays out of the audit log`);
      if (el.disabled || el.readOnly) throw new Error(`${id} cannot be edited`);
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.focus();
      if (typeof el.select === "function") el.select();
      else if (el.isContentEditable) el.ownerDocument.defaultView.getSelection().selectAllChildren(el);
      else throw new Error(`${id} is not a text field`);
    },
    isSelect(id) { return get(id).tagName === "SELECT"; },
    choose(id, wanted) {
      const el = get(id);
      const o = [...el.options].find((o) => clean(o.text) === wanted || o.value === wanted);
      if (!o) throw new Error(`no option "${wanted}"; there are: ${[...el.options].map((o) => clean(o.text)).join(", ")}`);
      el.value = o.value;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    },
    element(id) { return get(id); },
  };
})();
