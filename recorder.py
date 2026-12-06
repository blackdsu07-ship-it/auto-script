#!/usr/bin/env python3
"""Browser recorder. Started by app.py as a subprocess (can also be run by hand).

It opens a real browser window, injects a small script into every page/frame,
and writes the user's actions to a JSON file as they happen.

    python recorder.py --url https://example.com --out steps.json --stop-file stop.flag
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from rr_core import SERVER_ARGS, new_step

INIT_JS = r"""
(() => {
  if (window.__rrInstalled) return;
  window.__rrInstalled = true;

  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const q = (s) => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const TEST_ATTRS = ['data-testid', 'data-test-id', 'data-test', 'data-qa', 'data-cy', 'data-automation-id'];
  const DYNAMIC = /\d{4,}|[0-9a-f]{8}-[0-9a-f]{4}|^:r|^ember\d+|^radix-|^headlessui|^react-aria/i;
  const TEXT_INPUT_BLOCK = ['checkbox', 'radio', 'button', 'submit', 'reset', 'image', 'file', 'range', 'color', 'hidden'];

  const emit = (p) => {
    try {
      p.url = location.href;
      const r = window.__rrEmit && window.__rrEmit(p);
      if (r && r.catch) r.catch(() => {});
    } catch (e) {}
  };
  const countCss = (sel) => { try { return document.querySelectorAll(sel).length; } catch (e) { return 0; } };
  const unique = (sel) => countCss(sel) === 1;
  const typeOf = (el) => (el.type || '').toLowerCase();

  const roleOf = (el) => {
    const r = el.getAttribute('role'); if (r) return r;
    const t = el.tagName.toLowerCase();
    if (t === 'a' && el.hasAttribute('href')) return 'link';
    if (t === 'button') return 'button';
    if (t === 'select') return 'combobox';
    if (t === 'textarea') return 'textbox';
    if (t === 'input') {
      const ty = typeOf(el) || 'text';
      if (['button', 'submit', 'reset', 'image'].includes(ty)) return 'button';
      if (ty === 'checkbox') return 'checkbox';
      if (ty === 'radio') return 'radio';
      if (['text', 'email', 'tel', 'url', 'search'].includes(ty)) return 'textbox';
    }
    return null;
  };

  const nameOf = (el) => {
    const al = el.getAttribute('aria-label'); if (al) return norm(al);
    const lb = el.getAttribute('aria-labelledby');
    if (lb) {
      const t = lb.split(/\s+/).map((id) => document.getElementById(id)).filter(Boolean)
        .map((e) => norm(e.innerText || e.textContent)).join(' ');
      if (t) return t;
    }
    if (el.labels && el.labels.length) {
      const t = norm(el.labels[0].innerText || el.labels[0].textContent); if (t) return t;
    }
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && ['button', 'submit', 'reset'].includes(typeOf(el))) return norm(el.value);
    if (tag === 'input' || tag === 'textarea') return norm(el.placeholder || el.title || '');
    const t = norm(el.innerText || el.textContent); if (t) return t.slice(0, 80);
    return norm(el.getAttribute('title') || el.getAttribute('alt') || '');
  };

  const describe = (el) => {
    const role = roleOf(el) || el.tagName.toLowerCase();
    const n = nameOf(el) || el.getAttribute('name') || el.id || '';
    return n ? role + ' "' + n.slice(0, 40) + '"' : role;
  };

  const cssPath = (el) => {
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur.id && !DYNAMIC.test(cur.id) && unique('[id="' + q(cur.id) + '"]')) {
        parts.unshift('[id="' + q(cur.id) + '"]');
        break;
      }
      let part = cur.tagName.toLowerCase();
      const parent = cur.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
        if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(cur) + 1) + ')';
      }
      parts.unshift(part);
      cur = cur.parentElement;
    }
    return parts.join(' > ');
  };

  // Ordered best -> worst. The player tries them in this order.
  const candidates = (el) => {
    const out = [];
    const add = (s) => { if (s && !out.includes(s)) out.push(s); };
    const tag = el.tagName.toLowerCase();
    const tryCss = (s) => { if (unique(s)) add('css=' + s); };

    for (const a of TEST_ATTRS) {
      const v = el.getAttribute(a);
      if (v) tryCss('[' + a + '="' + q(v) + '"]');
    }
    if (el.id && !DYNAMIC.test(el.id)) tryCss('[id="' + q(el.id) + '"]');
    const nm = el.getAttribute('name');
    if (nm) {
      tryCss(tag + '[name="' + q(nm) + '"]');
      if (['radio', 'checkbox'].includes(typeOf(el)) && el.value) {
        tryCss(tag + '[name="' + q(nm) + '"][value="' + q(el.value) + '"]');
      }
    }
    const al = el.getAttribute('aria-label'); if (al) tryCss(tag + '[aria-label="' + q(al) + '"]');
    const ph = el.getAttribute('placeholder'); if (ph) tryCss(tag + '[placeholder="' + q(ph) + '"]');
    const href = el.getAttribute('href');
    if (tag === 'a' && href && href.length < 200 && !href.startsWith('javascript')) tryCss('a[href="' + q(href) + '"]');

    const role = roleOf(el), nm2 = nameOf(el);
    if (role && nm2 && nm2.length <= 60) add('role=' + role + '[name="' + q(nm2) + '"]');

    const txt = norm(el.innerText || '');
    if (txt && txt.length <= 50 && el.children.length <= 4 && !['input', 'textarea', 'select'].includes(tag)) {
      const low = txt.toLowerCase();
      const same = Array.from(document.querySelectorAll(tag)).filter((e) => norm(e.textContent).toLowerCase().includes(low));
      if (same.length === 1) add('css=' + tag + ':has-text("' + q(txt) + '")');
    }
    add('css=' + cssPath(el));
    return out.slice(0, 5);
  };

  const INTERACTIVE = 'a,button,input,select,textarea,summary,label,[role=button],[role=link],[role=menuitem],[role=tab],[role=checkbox],[role=radio],[role=option],[role=switch],[onclick]';
  const targetOf = (e) => {
    let el = e.composedPath ? e.composedPath()[0] : e.target;
    if (!(el instanceof Element)) el = el.parentElement || document.body;
    return el.closest(INTERACTIVE) || el;
  };
  const editableRoot = (el) => {
    let r = el;
    while (r.parentElement && r.parentElement.isContentEditable) r = r.parentElement;
    return r;
  };
  const isTextInput = (el) => !!el && el.nodeType === 1 && (
    (el.tagName === 'INPUT' && !TEXT_INPUT_BLOCK.includes(typeOf(el) || 'text')) ||
    el.tagName === 'TEXTAREA' || el.isContentEditable);
  const valueOf = (el) => (el.isContentEditable ? el.innerText : el.value);

  // ---- typing: remember touched fields, emit one "fill" per field ----------
  const pending = new Set();
  const lastVal = new WeakMap();
  const flushPending = () => {
    pending.forEach((el) => {
      if (!el.isConnected) return;
      const v = valueOf(el);
      if (lastVal.get(el) === v) return;   // nothing new since the last emitted fill
      lastVal.set(el, v);
      emit({
        action: 'fill', selectors: candidates(el), value: v,
        label: describe(el), sensitive: typeOf(el) === 'password',
      });
    });
    pending.clear();
  };
  document.addEventListener('input', (e) => {
    let el = e.composedPath ? e.composedPath()[0] : e.target;
    if (!(el instanceof Element)) return;
    if (el.isContentEditable) el = editableRoot(el);
    if (isTextInput(el)) pending.add(el);
  }, true);
  document.addEventListener('focusout', flushPending, true);
  document.addEventListener('mousedown', flushPending, true);
  window.addEventListener('pagehide', flushPending, true);

  const flash = (el) => {
    const old = el.style.outline;
    el.style.outline = '3px solid #2e7d32';
    setTimeout(() => { el.style.outline = old; }, 600);
  };

  // ---- clicks --------------------------------------------------------------
  document.addEventListener('click', (e) => {
    if (!e.isTrusted) return;
    const el = targetOf(e);
    flushPending();
    if (e.altKey) {            // Alt+click = add a "text contains" check instead of clicking
      e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
      emit({ action: 'assert_text', selectors: candidates(el),
             value: norm(el.innerText || el.value || '').slice(0, 120), label: describe(el) });
      flash(el);
      return;
    }
    const tag = el.tagName.toLowerCase(), ty = typeOf(el);
    if (isTextInput(el) || tag === 'select' || ty === 'file' || ty === 'checkbox' || ty === 'radio') return;
    // Enter inside a field makes the browser fire a synthetic click on the submit button: not a user click
    if (e.detail === 0 && lastEnter && Date.now() - lastEnter.t < 150 && el.form && el.form === lastEnter.form) return;
    if (tag === 'label' && el.control) return;   // label -> its control is handled via fill/change
    emit({ action: 'click', selectors: candidates(el), label: describe(el) });
  }, true);

  document.addEventListener('dblclick', (e) => {
    if (!e.isTrusted) return;
    const el = targetOf(e);
    emit({ action: 'dblclick', selectors: candidates(el), label: describe(el) });
  }, true);

  document.addEventListener('contextmenu', (e) => {
    if (!e.isTrusted) return;
    const el = targetOf(e);
    emit({ action: 'rightclick', selectors: candidates(el), label: describe(el) });
  }, true);

  // ---- select / checkbox / radio / file ------------------------------------
  document.addEventListener('change', (e) => {
    if (!e.isTrusted) return;
    const el = e.composedPath ? e.composedPath()[0] : e.target;
    if (!(el instanceof Element)) return;
    const tag = el.tagName.toLowerCase(), ty = typeOf(el);
    if (tag === 'select') {
      flushPending();
      const opt = el.selectedOptions && el.selectedOptions[0];
      emit({ action: 'select', selectors: candidates(el), value: el.value,
             optionLabel: opt ? norm(opt.textContent) : '', label: describe(el) });
    } else if (ty === 'checkbox' || ty === 'radio') {
      flushPending();
      emit({ action: el.checked ? 'check' : 'uncheck', selectors: candidates(el), label: describe(el) });
    } else if (ty === 'file') {
      emit({ action: 'upload', selectors: candidates(el),
             value: Array.from(el.files || []).map((f) => f.name).join(';'), label: describe(el) });
    } else if (isTextInput(el)) {
      pending.add(el); flushPending();
    }
  }, true);

  // ---- keyboard: only keys that matter (Enter to submit, Esc, combobox arrows)
  let lastEnter = null;
  document.addEventListener('keydown', (e) => {
    if (!e.isTrusted || e.ctrlKey || e.metaKey || e.altKey) return;
    if (!['Enter', 'Escape', 'ArrowDown', 'ArrowUp'].includes(e.key)) return;
    const el = e.composedPath ? e.composedPath()[0] : e.target;
    if (e.key === 'Enter' && el instanceof Element && el.tagName === 'INPUT') lastEnter = { t: Date.now(), form: el.form };
    if (!(el instanceof Element) || !isTextInput(el)) return;
    if (e.key === 'Enter' && el.tagName !== 'INPUT') return;
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') &&
        !(el.getAttribute('role') === 'combobox' || el.hasAttribute('aria-autocomplete') ||
          el.hasAttribute('aria-expanded') || el.hasAttribute('list'))) return;
    flushPending();
    emit({ action: 'press', selectors: candidates(el), value: e.key, label: describe(el) });
  }, true);

  // ---- small "REC" badge (top frame only, outside <body>) ------------------
  if (window.top === window) {
    const mount = () => {
      if (!document.documentElement || document.getElementById('__rr_badge')) return;
      const host = document.createElement('div');
      host.id = '__rr_badge';
      host.style.cssText = 'all:initial;position:fixed;right:12px;bottom:12px;z-index:2147483647;pointer-events:none;';
      const root = host.attachShadow({ mode: 'open' });
      root.innerHTML = '<div style="font:600 12px/1 system-ui,sans-serif;color:#fff;background:#c62828;' +
        'padding:7px 10px;border-radius:999px;box-shadow:0 2px 8px rgba(0,0,0,.35);opacity:.92">' +
        '&#9679; REC &nbsp;|&nbsp; Alt+click adds a text check</div>';
      document.documentElement.appendChild(host);
    };
    if (document.documentElement) mount(); else document.addEventListener('DOMContentLoaded', mount);
  }
})();
"""

DESC = {
    "click": "Click {l}", "dblclick": "Double-click {l}", "rightclick": "Right-click {l}",
    "fill": "Type into {l}", "select": "Choose option in {l}", "check": "Check {l}",
    "uncheck": "Uncheck {l}", "press": "Press {v} in {l}", "upload": "Upload file to {l}",
    "assert_text": "Check text of {l}",
}


class Recorder:
    def __init__(self, out_path, mask_passwords=True, nav_window=6.0):
        self.out = Path(out_path)
        self.steps: list[dict] = []
        self.mask = mask_passwords
        self.nav_window = nav_window
        self.ctx = None
        self.ready = False
        self.last_user = time.time()
        self.last_url = None

    # ---- persistence -------------------------------------------------------
    def flush(self):
        tmp = self.out.with_suffix(".tmp")
        tmp.write_text(json.dumps({"steps": self.steps}, indent=2), encoding="utf-8")
        os.replace(tmp, self.out)

    # ---- wiring ------------------------------------------------------------
    def attach(self, ctx):
        self.ctx = ctx
        ctx.add_init_script(INIT_JS)
        ctx.expose_binding("__rrEmit", self._on_event)
        for pg in ctx.pages:
            self._hook(pg)
        ctx.on("page", self._hook)

    def _tab_index(self, page):
        try:
            return self.ctx.pages.index(page)
        except ValueError:
            return 0

    def _hook(self, page):
        def on_nav(frame):
            if frame != page.main_frame or not self.ready:
                return
            url = frame.url
            if url in ("about:blank", self.last_url):
                return
            self.last_url = url
            now = time.time()
            # a navigation with no recent user action = user typed a URL / used back-forward
            if now - self.last_user > self.nav_window:
                self._add(new_step("goto", value=url, tab=self._tab_index(page), desc=f"Open {url}"))
            self.last_user = now

        page.on("framenavigated", on_nav)

    def _on_event(self, source, ev):
        try:
            self._handle(source, ev)
        except Exception as exc:  # never break the page because of a recorder bug
            print("recorder error:", repr(exc), file=sys.stderr, flush=True)

    # ---- event -> step -----------------------------------------------------
    def _handle(self, source, ev):
        page, frame = source["page"], source["frame"]
        tab = self._tab_index(page)
        fr = None if frame == page.main_frame else {"url": frame.url, "name": frame.name}
        action = ev["action"]
        value = ev.get("value", "") or ""
        if ev.get("sensitive") and self.mask:
            value = "{{password}}"
        label = ev.get("label", "")
        step = new_step(
            action, ev.get("selectors"), value, tab=tab, frame=fr, url=ev.get("url", ""),
            desc=DESC.get(action, action).format(l=label, v=value),
        )
        if ev.get("optionLabel"):
            step["optionLabel"] = ev["optionLabel"]

        first = (step["selectors"] or [""])[0]
        if action == "dblclick":  # browser sends click, click, dblclick -> keep only the dblclick
            for _ in range(2):
                if self.steps and self.steps[-1]["action"] == "click" and (self.steps[-1]["selectors"] or [""])[0] == first:
                    self.steps.pop()
        if action == "fill" and self.steps:
            last = self.steps[-1]
            if last["action"] == "fill" and (last["selectors"] or [""])[0] == first and last["tab"] == tab and last.get("frame") == fr:
                last["value"] = value
                self.last_user = time.time()
                self.flush()
                return
        self._add(step)

    def _add(self, step):
        self.steps.append(step)
        self.last_user = time.time()
        self.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file", required=True)
    ap.add_argument("--chrome", action="store_true", help="use installed Google Chrome")
    ap.add_argument("--keep-passwords", action="store_true", help="store typed passwords in the script")
    ap.add_argument("--storage-in")
    ap.add_argument("--storage-out")
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    rec = Recorder(args.out, mask_passwords=not args.keep_passwords)
    with sync_playwright() as p:
        launch = {"headless": args.headless, "args": ["--start-maximized"]}
        if args.chrome:
            launch["channel"] = "chrome"
        if args.headless:
            launch["args"] = SERVER_ARGS
        try:
            browser = p.chromium.launch(**launch)
        except Exception as exc:
            if "channel" in launch and "is not found" in str(exc):
                launch.pop("channel")
                browser = p.chromium.launch(**launch)
            else:
                raise
        ctx_kw = {"no_viewport": True} if not args.headless else {"viewport": {"width": 1280, "height": 800}}
        if args.storage_in and os.path.exists(args.storage_in):
            ctx_kw["storage_state"] = args.storage_in
        ctx = browser.new_context(**ctx_kw)
        rec.attach(ctx)
        page = ctx.new_page()
        rec._add(new_step("goto", value=args.url, desc=f"Open {args.url}"))
        try:
            page.goto(args.url, wait_until="domcontentloaded")
        except Exception as exc:
            print("initial navigation failed:", exc, file=sys.stderr, flush=True)
        rec.last_url = page.url
        rec.ready = True
        print("recording", flush=True)

        last_save = 0.0
        try:
            while not os.path.exists(args.stop_file):
                pages = ctx.pages
                if not pages or not browser.is_connected():
                    break
                try:
                    pages[0].wait_for_timeout(300)
                except Exception:
                    break
                if args.storage_out and time.time() - last_save > 4:
                    last_save = time.time()
                    try:
                        ctx.storage_state(path=args.storage_out)
                    except Exception:
                        pass
        except KeyboardInterrupt:
            pass
        if args.storage_out:
            try:
                ctx.storage_state(path=args.storage_out)
            except Exception:
                pass
        rec.flush()
        try:
            browser.close()
        except Exception:
            pass
    print("done", flush=True)


if __name__ == "__main__":
    main()
