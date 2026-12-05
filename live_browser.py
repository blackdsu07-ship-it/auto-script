#!/usr/bin/env python3
"""Headless recorder for servers / cloud (no screen needed).

app.py starts this as a subprocess and talks to it through a control folder:

    <live-dir>/cmd/*.json   commands from the UI (click, type, key, scroll, goto, ...)
    <live-dir>/live.jpg     latest screenshot of the active tab (shown in the page)
    <live-dir>/state.json   url / title / tabs / viewport size
    <live-dir>/stop         create this file to finish

Commands are executed with real mouse/keyboard input, so the same injected
recorder script captures them exactly like a human using the site.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from recorder import Recorder
from rr_core import SERVER_ARGS, new_step


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--live-dir", required=True)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--keep-passwords", action="store_true")
    ap.add_argument("--storage-in")
    ap.add_argument("--storage-out")
    args = ap.parse_args()

    W, H = args.width, args.height
    live = Path(args.live_dir)
    (live / "cmd").mkdir(parents=True, exist_ok=True)
    stop_file = live / "stop"
    rec = Recorder(args.out, mask_passwords=not args.keep_passwords)
    state = {"active": 0}

    def shoot(page):
        try:
            tmp = str(live / "live.tmp.jpg")
            page.screenshot(path=tmp, type="jpeg", quality=60)
            os.replace(tmp, live / "live.jpg")
        except Exception:
            pass

    def write_state(ctx, page):
        tabs = []
        for i, pg in enumerate(ctx.pages):
            try:
                title = pg.title() if pg == page else ""
            except Exception:
                title = ""
            tabs.append({"i": i, "url": pg.url, "title": title})
        data = {"url": page.url, "tabs": tabs, "active": state["active"], "w": W, "h": H, "ts": time.time()}
        tmp = live / "state.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, live / "state.json")

    def run_cmd(c, page):
        t = c.get("type")
        if t == "click":
            alt = bool(c.get("alt"))
            if alt:
                page.keyboard.down("Alt")
            try:
                page.mouse.click(float(c["x"]), float(c["y"]), button=c.get("button", "left"),
                                 click_count=2 if c.get("dbl") else 1)
            finally:
                if alt:
                    page.keyboard.up("Alt")
        elif t == "type":
            page.keyboard.type(str(c.get("text", "")), delay=12)
        elif t == "key":
            page.keyboard.press(str(c["key"]))
        elif t == "clear":
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
        elif t == "scroll":
            page.mouse.move(W / 2, H / 2)
            page.mouse.wheel(0, float(c.get("dy", 400)))
        elif t == "goto":
            url = str(c["url"]).strip()
            if "://" not in url:
                url = "https://" + url
            rec._add(new_step("goto", value=url, tab=state["active"], desc=f"Open {url}"))
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
        elif t in ("back", "forward", "reload"):
            {"back": page.go_back, "forward": page.go_forward, "reload": page.reload}[t](wait_until="domcontentloaded")
            if t != "reload":
                rec._add(new_step("goto", value=page.url, tab=state["active"], desc=f"Open {page.url}"))
        elif t == "tab":
            state["active"] = int(c["i"])

    def process_commands(page) -> bool:
        did = False
        for f in sorted((live / "cmd").glob("*.json")):
            try:
                cmd = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                cmd = None
            try:
                f.unlink()
            except OSError:
                pass
            if not cmd:
                continue
            did = True
            try:
                run_cmd(cmd, page)
            except Exception as exc:
                print("command failed:", cmd.get("type"), str(exc).split("\n")[0], file=sys.stderr, flush=True)
            if cmd.get("type") == "tab":
                break
        return did

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=SERVER_ARGS)
        ctx_kw = {"viewport": {"width": W, "height": H}}
        if args.storage_in and os.path.exists(args.storage_in):
            ctx_kw["storage_state"] = args.storage_in
        ctx = browser.new_context(**ctx_kw)
        rec.attach(ctx)

        def on_new_page(pg):  # follow popups / new tabs
            try:
                state["active"] = ctx.pages.index(pg)
            except ValueError:
                state["active"] = max(0, len(ctx.pages) - 1)

        ctx.on("page", on_new_page)
        page = ctx.new_page()
        rec._add(new_step("goto", value=args.url, desc=f"Open {args.url}"))
        try:
            page.goto(args.url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            print("initial navigation failed:", str(exc).split("\n")[0], file=sys.stderr, flush=True)
        rec.last_url = page.url
        rec.ready = True
        print("recording", flush=True)

        last_shot, last_save = 0.0, 0.0
        try:
            while not stop_file.exists():
                pages = ctx.pages
                if not pages or not browser.is_connected():
                    break
                state["active"] = max(0, min(state["active"], len(pages) - 1))
                page = pages[state["active"]]
                did = process_commands(page)
                pages = ctx.pages
                if not pages:
                    break
                page = pages[max(0, min(state["active"], len(pages) - 1))]
                now = time.time()
                if did or now - last_shot > 0.7:
                    shoot(page)
                    write_state(ctx, page)
                    last_shot = time.time()
                if args.storage_out and now - last_save > 5:
                    last_save = now
                    try:
                        ctx.storage_state(path=args.storage_out)
                    except Exception:
                        pass
                try:
                    page.wait_for_timeout(120)
                except Exception:
                    break
        except KeyboardInterrupt:
            pass

        # commit a half-typed field (recorder emits "fill" on blur)
        try:
            pg = ctx.pages[state["active"]]
            pg.evaluate("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
            pg.wait_for_timeout(400)
        except Exception:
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
