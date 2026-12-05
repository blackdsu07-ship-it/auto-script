"""Shared logic for the Record & Replay tool.

* step model + variable substitution
* resilient element lookup (tries several selectors, waits, prefers unique matches)
* step execution used by player.py
* export of a script to a standalone Playwright (Python) file
"""
from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

ACTIONS = [
    "goto", "click", "dblclick", "rightclick", "hover", "fill", "select",
    "check", "uncheck", "press", "upload", "wait", "wait_for", "wait_url",
    "assert_text", "assert_visible", "assert_url", "screenshot",
]
NEEDS_TARGET = {
    "click", "dblclick", "rightclick", "hover", "fill", "select", "check",
    "uncheck", "upload", "wait_for", "assert_text", "assert_visible",
}
VAR_RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")
# Chromium flags needed inside containers / servers
SERVER_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]


class StepError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Step helpers
# --------------------------------------------------------------------------- #
def new_step(action: str, selectors=None, value: str = "", **extra) -> dict:
    step = {
        "id": uuid.uuid4().hex[:8],
        "enabled": True,
        "action": action,
        "selectors": list(selectors or []),
        "value": value,
        "tab": 0,
        "frame": None,
        "timeout": None,
        "desc": extra.pop("desc", f"{action} {value}".strip()),
    }
    step.update(extra)
    return step


def ensure_ids(steps: list[dict]) -> list[dict]:
    for s in steps:
        s.setdefault("id", uuid.uuid4().hex[:8])
        s.setdefault("enabled", True)
        s.setdefault("selectors", [])
        s.setdefault("value", "")
        s.setdefault("tab", 0)
    return steps


def substitute(text: str, variables: dict) -> str:
    def rep(m):
        key = m.group(1)
        val = variables.get(key)
        return m.group(0) if val is None or val == "" else str(val)

    return VAR_RE.sub(rep, text or "")


# --------------------------------------------------------------------------- #
# Lookup
# --------------------------------------------------------------------------- #
def get_page(ctx, tab: int, timeout_ms: int):
    """Return the page at index `tab` (waits for popups/new tabs to appear)."""
    deadline = time.time() + timeout_ms / 1000
    while True:
        pages = ctx.pages
        if tab < len(pages):
            page = pages[tab]
            try:
                page.bring_to_front()
            except Exception:
                pass
            return page
        if time.time() > deadline:
            raise StepError(f"Tab #{tab} never opened")
        if pages:
            pages[0].wait_for_timeout(200)
        else:
            time.sleep(0.2)


def resolve_scope(page, frame_info, timeout_ms: int):
    """Main page, or the iframe matching the recorded name / url."""
    if not frame_info:
        return page
    deadline = time.time() + timeout_ms / 1000
    want_name = frame_info.get("name") or ""
    want_url = frame_info.get("url") or ""
    base = want_url.split("?")[0]
    while True:
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            if want_name and fr.name == want_name:
                return fr
            if want_url and (fr.url == want_url or (base and fr.url.split("?")[0] == base)):
                return fr
        if time.time() > deadline:
            raise StepError(f"iframe not found (name={want_name!r}, url={want_url!r})")
        page.wait_for_timeout(250)


def _scan(scope, selectors, visible):
    best = None
    for sel in selectors:
        full = f"{sel} >> visible=true" if visible else sel
        try:
            loc = scope.locator(full)
            n = loc.count()
        except Exception:
            continue
        if n == 1:
            return "unique", loc, sel
        if n > 1 and best is None:
            best = ("multi", loc.first, sel)
    return best


def find_locator(scope, page, selectors, timeout_ms, visible=True, grace_ms=1500):
    """Try every recorded selector until one matches exactly one element.

    * unique match on any selector  -> use it immediately
    * only ambiguous matches        -> use the first after a short grace period
    * nothing visible               -> fall back to hidden-but-present elements
    """
    if not selectors:
        raise StepError("Step has no selector")
    start = time.time()
    deadline = start + timeout_ms / 1000
    while True:
        hit = _scan(scope, selectors, visible)
        if hit and hit[0] == "unique":
            return hit[1], hit[2]
        elapsed = (time.time() - start) * 1000
        if elapsed >= grace_ms:
            if hit:
                return hit[1], hit[2]
            if visible:
                hit = _scan(scope, selectors, False)
                if hit:
                    return hit[1], hit[2]
        if time.time() >= deadline:
            break
        page.wait_for_timeout(200)
    raise StepError(f"Element not found. Tried {len(selectors)} selector(s), first: {selectors[0]}")


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #
def run_step(ctx, step: dict, opts: dict, variables: dict, run_dir: Path, index: int) -> str:
    """Execute one step. Returns a short message. Raises on failure."""
    a = step["action"]
    timeout = int(float(step.get("timeout") or 0) * 1000) or int(opts["timeout_ms"])
    page = get_page(ctx, int(step.get("tab") or 0), timeout)

    value = substitute(str(step.get("value") or ""), variables)
    if a in ("fill", "goto", "select", "press", "upload", "assert_text", "assert_url", "wait_url"):
        missing = VAR_RE.findall(value)
        if missing:
            raise StepError("Variable not set: " + ", ".join(sorted(set(missing))))
    sels = step.get("selectors") or []
    msg = ""

    if a == "goto":
        page.goto(value, wait_until="domcontentloaded", timeout=timeout)
        msg = value
    elif a == "wait":
        page.wait_for_timeout(int(float(value or 1) * 1000))
    elif a == "wait_url":
        page.wait_for_url(lambda u: value in u, timeout=timeout)
    elif a == "assert_url":
        deadline = time.time() + timeout / 1000
        while value not in page.url:
            if time.time() > deadline:
                raise StepError(f"URL {page.url!r} does not contain {value!r}")
            page.wait_for_timeout(200)
    elif a == "screenshot":
        path = run_dir / f"step_{index + 1}.png"
        page.screenshot(path=str(path))
        msg = path.name
    elif a == "press" and not sels:
        page.keyboard.press(value)
    else:
        scope = resolve_scope(page, step.get("frame"), timeout)
        loc, used = find_locator(scope, page, sels, timeout, visible=(a != "upload"))
        msg = used
        if a == "click":
            loc.click(timeout=timeout)
        elif a == "dblclick":
            loc.dblclick(timeout=timeout)
        elif a == "rightclick":
            loc.click(button="right", timeout=timeout)
        elif a == "hover":
            loc.hover(timeout=timeout)
        elif a == "check":
            loc.check(timeout=timeout)
        elif a == "uncheck":
            loc.uncheck(timeout=timeout)
        elif a == "fill":
            delay = int(opts.get("type_delay_ms") or 0)
            if delay > 0:
                loc.click(timeout=timeout)
                loc.fill("", timeout=timeout)
                loc.press_sequentially(value, delay=delay)
            else:
                try:
                    loc.fill(value, timeout=timeout)
                except Exception:
                    # custom widgets that refuse fill(): focus, select all, type
                    loc.click(timeout=timeout)
                    page.keyboard.press("Control+A")
                    page.keyboard.type(value)
        elif a == "select":
            try:
                loc.select_option(value=value, timeout=timeout)
            except Exception:
                label = step.get("optionLabel") or value
                loc.select_option(label=label, timeout=timeout)
        elif a == "press":
            loc.press(value, timeout=timeout)
        elif a == "upload":
            if not value:
                return "skipped (no file path set)"
            loc.set_input_files([v for v in value.split(";") if v], timeout=timeout)
        elif a == "wait_for" or a == "assert_visible":
            pass  # find_locator already proved it exists
        elif a == "assert_text":
            deadline = time.time() + timeout / 1000
            while True:
                text = " ".join((loc.inner_text(timeout=timeout) or "").split())
                if " ".join(value.split()) in text:
                    break
                if time.time() > deadline:
                    raise StepError(f"Text {value!r} not found in {text[:80]!r}")
                page.wait_for_timeout(250)
        else:
            raise StepError(f"Unknown action: {a}")

    if a not in ("wait", "screenshot"):
        wait_after = int(opts.get("wait_after_ms") or 0)
        if wait_after:
            page.wait_for_timeout(wait_after)
        if opts.get("wait_networkidle"):
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
    return msg


# --------------------------------------------------------------------------- #
# Export to standalone Playwright code
# --------------------------------------------------------------------------- #
_HELPERS = r'''"""Generated by Record & Replay. Run:  python this_file.py"""
import re
import time
from playwright.sync_api import sync_playwright

VARS = __VARS__


def sub(text):
    return re.sub(r"\{\{\s*([\w.-]+)\s*\}\}", lambda m: str(VARS.get(m.group(1)) or m.group(0)), text)


def tab(ctx, n, timeout=15000):
    start = time.time()
    while len(ctx.pages) <= n:
        if time.time() - start > timeout / 1000:
            raise TimeoutError(f"tab {n} did not open")
        ctx.pages[0].wait_for_timeout(200)
    ctx.pages[n].bring_to_front()
    return ctx.pages[n]


def frame_of(page, name, url):
    for fr in page.frames:
        if fr != page.main_frame and ((name and fr.name == name) or (url and fr.url == url)):
            return fr
    raise RuntimeError(f"iframe not found: {name or url}")


def find(scope, page, selectors, timeout=15000, visible=True):
    """Try each selector until exactly one element matches (falls back to the first match)."""
    start = time.time()
    while True:
        first = None
        for sel in selectors:
            loc = scope.locator(sel + (" >> visible=true" if visible else ""))
            n = loc.count()
            if n == 1:
                return loc
            if n > 1 and first is None:
                first = loc.first
        if first is not None and time.time() - start > 1.5:
            return first
        if time.time() - start > timeout / 1000:
            raise TimeoutError(f"Element not found: {selectors[0]}")
        page.wait_for_timeout(200)

'''


def export_python(script: dict) -> str:
    steps = [s for s in script.get("steps", []) if s.get("enabled", True)]
    out = [_HELPERS.replace("__VARS__", repr({k: "" for k in (script.get("variables") or {})}))]
    out += [
        "def run(headless=False):",
        "    with sync_playwright() as p:",
        "        browser = p.chromium.launch(headless=headless)",
        "        ctx = browser.new_context()",
        "        ctx.set_default_timeout(15000)",
        "        page = ctx.new_page()",
    ]
    cur_tab = 0
    for i, s in enumerate(steps, 1):
        a, v, sels = s["action"], s.get("value", ""), s.get("selectors") or []
        tab_i = int(s.get("tab") or 0)
        out.append(f"        # {i}. " + " ".join(str(s.get('desc', a)).split()))
        if tab_i != cur_tab:
            out.append(f"        page = tab(ctx, {tab_i})")
            cur_tab = tab_i
        fr = s.get("frame")
        scope = f"frame_of(page, {fr.get('name', '')!r}, {fr.get('url', '')!r})" if fr else "page"
        target = f"find({scope}, page, {sels!r})"
        if a == "goto":
            out.append(f'        page.goto(sub({v!r}), wait_until="domcontentloaded")')
        elif a in ("click", "dblclick", "hover", "check", "uncheck"):
            method = {"click": "click", "dblclick": "dblclick", "hover": "hover", "check": "check", "uncheck": "uncheck"}[a]
            out.append(f"        {target}.{method}()")
        elif a == "rightclick":
            out.append(f'        {target}.click(button="right")')
        elif a == "fill":
            out.append(f"        {target}.fill(sub({v!r}))")
        elif a == "select":
            out.append(f"        {target}.select_option({v!r})")
        elif a == "press":
            out.append(f"        {target}.press({v!r})" if sels else f"        page.keyboard.press({v!r})")
        elif a == "upload":
            out.append(f"        find({scope}, page, {sels!r}, visible=False).set_input_files({v!r}.split(';'))")
        elif a == "wait":
            out.append(f"        page.wait_for_timeout(int(float({v or '1'!r}) * 1000))")
        elif a in ("wait_for", "assert_visible"):
            out.append(f"        {target}")
        elif a == "wait_url":
            out.append(f"        page.wait_for_url(lambda u: sub({v!r}) in u)")
        elif a == "assert_text":
            out.append(f"        assert sub({v!r}) in {target}.inner_text()")
        elif a == "assert_url":
            out.append(f"        assert sub({v!r}) in page.url")
        elif a == "screenshot":
            out.append(f'        page.screenshot(path="step_{i}.png")')
    out += ["        browser.close()", "", "", 'if __name__ == "__main__":', "    run()", ""]
    return "\n".join(out)
