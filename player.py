#!/usr/bin/env python3
"""Replays a recorded script. Started by app.py as a subprocess (can also be run by hand).

    python player.py --script my_script.json --log run.jsonl --run-dir runs/x
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from rr_core import SERVER_ARGS, run_step


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--vars-file")
    ap.add_argument("--browser", default="chromium", choices=["chromium", "firefox", "webkit"])
    ap.add_argument("--chrome", action="store_true", help="use installed Google Chrome")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--slow-mo", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=15.0, help="seconds to wait for each step")
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--type-delay", type=int, default=0, help="ms between typed characters (0 = instant fill)")
    ap.add_argument("--wait-after", type=int, default=0, help="ms pause after every step")
    ap.add_argument("--networkidle", action="store_true", help="wait for network idle after each step")
    ap.add_argument("--continue-on-error", action="store_true")
    ap.add_argument("--hold", type=float, default=0, help="keep the window open N seconds at the end")
    ap.add_argument("--live-shot", help="write a screenshot here after every step (for the in-page live view)")
    ap.add_argument("--storage-in")
    ap.add_argument("--storage-out")
    args = ap.parse_args()

    script = json.loads(Path(args.script).read_text(encoding="utf-8"))
    steps = script.get("steps", [])
    variables = dict(script.get("variables") or {})
    if args.vars_file and os.path.exists(args.vars_file):
        raw = Path(args.vars_file).read_text(encoding="utf-8").strip()
        variables.update(json.loads(raw) if raw else {})
        try:
            os.remove(args.vars_file)  # may contain passwords
        except OSError:
            pass

    if not args.headless and sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        args.headless = True  # no screen on this machine: a visible window is impossible

    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    log_f = open(args.log, "a", encoding="utf-8", buffering=1)

    def log(**kw):
        kw["t"] = round(time.time(), 2)
        log_f.write(json.dumps(kw) + "\n")
        log_f.flush()

    opts = {
        "timeout_ms": int(args.timeout * 1000),
        "type_delay_ms": args.type_delay,
        "wait_after_ms": args.wait_after,
        "wait_networkidle": args.networkidle,
    }
    failures = 0
    log(status="started", total=len(steps))

    def live_shot(ctx):
        if not args.live_shot:
            return
        try:
            tmp = args.live_shot + ".tmp.jpg"
            ctx.pages[-1].screenshot(path=tmp, type="jpeg", quality=60)
            os.replace(tmp, args.live_shot)
        except Exception:
            pass

    with sync_playwright() as p:
        launch = {"headless": args.headless, "slow_mo": args.slow_mo}
        if args.chrome and args.browser == "chromium":
            launch["channel"] = "chrome"
        if args.headless and args.browser == "chromium":
            launch["args"] = SERVER_ARGS
        try:
            browser = getattr(p, args.browser).launch(**launch)
        except Exception as exc:
            if "channel" in launch and "is not found" in str(exc):
                # Google Chrome isn't installed here (typical on servers): use the bundled Chromium
                launch.pop("channel")
                browser = getattr(p, args.browser).launch(**launch)
            else:
                raise
        ctx_kw = {"viewport": {"width": 1366, "height": 850}} if args.headless else {"no_viewport": True}
        if args.storage_in and os.path.exists(args.storage_in):
            ctx_kw["storage_state"] = args.storage_in
        ctx = browser.new_context(**ctx_kw)
        ctx.set_default_timeout(opts["timeout_ms"])
        ctx.new_page()

        for i, step in enumerate(steps):
            if not step.get("enabled", True):
                log(i=i, status="skipped", msg="disabled")
                continue
            log(i=i, status="running")
            t0 = time.time()
            ok, err, msg = False, "", ""
            for attempt in range(args.retries + 1):
                try:
                    msg = run_step(ctx, step, opts, variables, run_dir, i)
                    ok = True
                    break
                except Exception as exc:
                    err = " ".join(str(exc).split("\n")[:2])[:400]
                    if attempt < args.retries:
                        log(i=i, status="retry", msg=err)
                        try:
                            ctx.pages[-1].wait_for_timeout(800)
                        except Exception:
                            time.sleep(0.8)
            ms = int((time.time() - t0) * 1000)
            live_shot(ctx)
            if ok:
                log(i=i, status="ok", ms=ms, msg=msg)
                continue
            failures += 1
            shot = ""
            try:
                shot = f"fail_step_{i + 1}.png"
                ctx.pages[-1].screenshot(path=str(run_dir / shot))
            except Exception:
                shot = ""
            log(i=i, status="failed", ms=ms, msg=err, shot=shot)
            if not args.continue_on_error:
                break

        if args.storage_out:
            try:
                ctx.storage_state(path=args.storage_out)
            except Exception:
                pass
        if args.hold and not args.headless:
            time.sleep(args.hold)
        try:
            browser.close()
        except Exception:
            pass

    log(status="done", failures=failures)
    log_f.close()
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
