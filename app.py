"""Record & Replay - browser automation recorder with a Streamlit UI.

Run:  streamlit run app.py
"""
from __future__ import annotations

import hmac
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pandas as pd
import streamlit as st
from PIL import Image

try:
    from streamlit_image_coordinates import streamlit_image_coordinates
except Exception:  # optional: only needed for the in-page browser
    streamlit_image_coordinates = None

from rr_core import ACTIONS, ensure_ids, export_python, new_step

BASE = Path(__file__).parent
DATA = BASE / "rr_data"
SCRIPTS, SESSIONS, RUNS, TMP = (DATA / d for d in ("scripts", "sessions", "runs", "tmp"))
for d in (SCRIPTS, SESSIONS, RUNS, TMP):
    d.mkdir(parents=True, exist_ok=True)

st.set_page_config(page_title="Record & Replay", page_icon="🎬", layout="wide")
ss = st.session_state

DISPLAY_W = 960  # width of the in-page browser picture


def _secret(name):
    try:
        return st.secrets.get(name)
    except Exception:
        return None


# Optional password (strongly recommended on a public server: this tool can browse any URL)
PASSWORD = os.environ.get("RR_PASSWORD") or _secret("RR_PASSWORD") or ""
if PASSWORD and not ss.get("authed"):
    st.title("🎬 Record & Replay")
    entered = st.text_input("Password", type="password")
    if entered:
        if hmac.compare_digest(entered.encode(), str(PASSWORD).encode()):
            ss.authed = True
            st.rerun()
        else:
            st.error("Wrong password")
    st.stop()

STATUS_ICON = {"ok": "✅", "failed": "❌", "running": "⏳", "retry": "🔁", "skipped": "⏭️", "pending": "·"}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def safe_name(name: str) -> str:
    return re.sub(r"[^\w\-]+", "_", (name or "").strip()).strip("_") or "untitled"


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_script(script: dict):
    script["name"] = safe_name(script.get("name"))
    (SCRIPTS / f"{script['name']}.json").write_text(json.dumps(script, indent=2), encoding="utf-8")


def list_scripts():
    return sorted(p.stem for p in SCRIPTS.glob("*.json"))


def steps_to_df(steps):
    return pd.DataFrame(
        [
            {
                "id": s["id"],
                "on": bool(s.get("enabled", True)),
                "action": s["action"],
                "selectors": "  ||  ".join(s.get("selectors") or []),
                "value": s.get("value", ""),
                "timeout_s": s.get("timeout"),
                "tab": int(s.get("tab") or 0),
                "desc": s.get("desc", ""),
            }
            for s in steps
        ],
        columns=["id", "on", "action", "selectors", "value", "timeout_s", "tab", "desc"],
    )


def df_to_steps(df, original):
    by_id = {s["id"]: s for s in original}
    out = []
    for _, r in df.iterrows():
        rid = r.get("id")
        base = dict(by_id.get(rid, {})) if isinstance(rid, str) else {}
        base.setdefault("id", uuid.uuid4().hex[:8])
        base.setdefault("frame", None)
        t = r.get("timeout_s")
        base.update(
            enabled=bool(r["on"]) if not pd.isna(r["on"]) else True,
            action=r["action"] if isinstance(r["action"], str) and r["action"] else "click",
            selectors=[x.strip() for x in str(r["selectors"] or "").split("||") if x.strip()],
            value="" if pd.isna(r["value"]) else str(r["value"]),
            timeout=None if pd.isna(t) or not t else float(t),
            tab=0 if pd.isna(r["tab"]) else int(r["tab"]),
            desc="" if pd.isna(r["desc"]) else str(r["desc"]),
        )
        out.append(base)
    return out


def set_script(script: dict):
    script["steps"] = ensure_ids(script.get("steps", []))
    script.setdefault("variables", {"password": ""})
    ss.script = script
    ss.rev = ss.get("rev", 0) + 1


def default_remote() -> bool:
    """On a headless Linux box (no display) the browser has to be shown inside the page."""
    if os.environ.get("RR_REMOTE") in ("0", "1"):
        return os.environ["RR_REMOTE"] == "1"
    return sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def send_cmd(rec, **cmd):
    """Queue a command (click/type/key/...) for the in-page browser worker."""
    d = Path(rec["live"]) / "cmd"
    d.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}_{uuid.uuid4().hex[:4]}.json"
    tmp = d / (name + ".tmp")
    tmp.write_text(json.dumps(cmd), encoding="utf-8")
    tmp.replace(d / name)


def live_controls(rec):
    """Address bar, typing box, keys, scroll, click mode for the in-page browser."""
    st.info("The browser runs on the server. **Click on the picture** to click in the page, use the box below to "
            "type into the field you clicked. Everything you do is recorded.")
    nav = st.columns([1, 1, 1, 6])
    for col, label, cmd in ((nav[0], "◀ Back", "back"), (nav[1], "▶ Forward", "forward"), (nav[2], "⟳ Reload", "reload")):
        if col.button(label, key=f"nav_{cmd}"):
            send_cmd(rec, type=cmd)
            time.sleep(0.8)
    with nav[3]:
        with st.form("goto_form", clear_on_submit=True, border=False):
            g1, g2 = st.columns([6, 1])
            u = g1.text_input("Go to", placeholder="Go to URL…  (e.g. https://example.com/login)", label_visibility="collapsed")
            if g2.form_submit_button("Go") and u.strip():
                send_cmd(rec, type="goto", url=u.strip())
                time.sleep(1.0)

    with st.form("type_form", clear_on_submit=True, border=False):
        t1, t2, t3, t4 = st.columns([6, 1.4, 1.4, 1])
        text = t1.text_input("Type", placeholder="Click a field in the picture, type here, press Send", label_visibility="collapsed")
        clear = t2.checkbox("Clear first")
        enter = t3.checkbox("Then Enter")
        if t4.form_submit_button("Send"):
            if clear:
                send_cmd(rec, type="clear")
            if text:
                send_cmd(rec, type="type", text=text)
            if enter:
                send_cmd(rec, type="key", key="Enter")
            time.sleep(0.8)

    k = st.columns([1, 1, 1, 1.3, 1, 1, 1.2, 1, 1])
    keys = [("Enter", "Enter"), ("Tab", "Tab"), ("Esc", "Escape"), ("⌫", "Backspace"), ("↑", "ArrowUp"), ("↓", "ArrowDown"), ("PgDn", "PageDown")]
    for col, (label, key) in zip(k, keys):
        if col.button(label, key=f"key_{key}", use_container_width=False):
            send_cmd(rec, type="key", key=key)
            time.sleep(0.6)
    if k[7].button("▲ Scroll", key="scroll_up"):
        send_cmd(rec, type="scroll", dy=-500)
        time.sleep(0.6)
    if k[8].button("▼ Scroll", key="scroll_down"):
        send_cmd(rec, type="scroll", dy=500)
        time.sleep(0.6)

    st.radio("Click mode", ["Click", "Double-click", "Right-click", "Text check"], horizontal=True, key="click_mode",
             help="Text check: clicking an element adds a 'text contains' check instead of clicking it.")

    state = read_json(Path(rec["live"]) / "state.json", {})
    tabs = state.get("tabs") or []
    if len(tabs) > 1:
        labels = [f"{t['i'] + 1}: {(t.get('title') or t.get('url') or '')[:40]}" for t in tabs]
        cur = int(state.get("active", 0))
        pick = st.radio("Tab", range(len(tabs)), index=min(cur, len(tabs) - 1), format_func=lambda i: labels[i],
                        horizontal=True, key="live_tab")
        if pick != cur:
            send_cmd(rec, type="tab", i=int(pick))
            time.sleep(0.8)


def live_view(rec):
    """The browser picture. Refreshes with the surrounding fragment; turns clicks into commands."""
    live = Path(rec["live"])
    state = read_json(live / "state.json", {})
    img_path = live / "live.jpg"
    if not img_path.exists():
        st.caption("⏳ Starting the browser…")
        return
    try:
        img = Image.open(img_path).convert("RGB")
    except Exception:
        return  # caught mid-write, the next refresh will work
    st.caption(f"🌐 {state.get('url', '')}")
    if streamlit_image_coordinates is None:
        st.image(img)
        st.error("Clicking needs `pip install streamlit-image-coordinates`.")
        return
    val = streamlit_image_coordinates(img, key="live_img", width=DISPLAY_W, image_format="JPEG", jpeg_quality=70)
    if val and val.get("unix_time") != ss.get("last_click_t"):
        ss.last_click_t = val["unix_time"]
        scale = state.get("w", img.width) / max(1, val["width"])
        mode = ss.get("click_mode", "Click")
        send_cmd(rec, type="click", x=val["x"] * scale, y=val["y"] * scale, dbl=mode == "Double-click",
                 button="right" if mode == "Right-click" else "left", alt=mode == "Text check")


@st.cache_resource(show_spinner=False)
def ensure_chromium() -> str:
    """Download Chromium once per server start (no-op when it is already there)."""
    try:
        res = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                             capture_output=True, text=True, timeout=600)
        return (res.stdout + res.stderr)[-1500:]
    except Exception as exc:
        return f"install failed: {exc}"


def playwright_ok() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #
if "script" not in ss:
    ss.script = {"name": "untitled", "start_url": "https://example.com", "variables": {"password": ""}, "steps": []}
    ss.rev = 0
    ss.rec = None
    ss.run = None

# --------------------------------------------------------------------------- #
# sidebar: script library
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.title("🎬 Record & Replay")
    st.caption("Record real browser actions, replay them reliably.")
    names = list_scripts()
    pick = st.selectbox("Saved scripts", ["—"] + names)
    c1, c2 = st.columns(2)
    if c1.button("Open", disabled=pick == "—"):
        set_script(read_json(SCRIPTS / f"{pick}.json", ss.script))
        st.rerun()
    if c2.button("Delete", disabled=pick == "—"):
        (SCRIPTS / f"{pick}.json").unlink(missing_ok=True)
        st.rerun()
    up = st.file_uploader("Import script (.json)", type="json")
    if up is not None and st.button("Import"):
        try:
            set_script(json.loads(up.getvalue().decode("utf-8")))
            save_script(ss.script)
            st.rerun()
        except Exception as exc:
            st.error(f"Not a valid script: {exc}")
    st.divider()
    no_display = default_remote()
    remote = st.toggle("Server mode (browser shown in this page)", value=no_display, key="remote",
                       disabled=no_display,
                       help="Turn on when Streamlit runs on a server / cloud / Docker. The browser runs headless "
                            "there and you control it by clicking the picture. Turn off to use a normal browser window "
                            "on your own PC.")
    remote = remote or no_display  # a machine without a screen can only run server mode
    if no_display:
        st.caption("No screen detected on this machine, so server mode is always on.")
    if remote:
        with st.spinner("First start: installing Chromium (about a minute)…"):
            install_log = ensure_chromium()
    with st.expander("Browser setup"):
        st.caption("If recording fails with “Executable doesn't exist”, install Chromium here.")
        if st.button("Install Chromium"):
            with st.spinner("Downloading Chromium (~150 MB)…"):
                res = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                                     capture_output=True, text=True)
            st.code((res.stdout + res.stderr)[-1500:] or "done")
            ensure_chromium.clear()
            st.caption("Missing Linux libraries? On a server use the Dockerfile, or run `playwright install-deps` as root.")
    with st.expander("Diagnose browser"):
        if st.button("Run diagnosis"):
            cwd = Path.cwd()
            lines = [f"working dir: {cwd}",
                     f"packages.txt in working dir: {(cwd / 'packages.txt').exists()}",
                     f"packages.txt next to app.py: {(BASE / 'packages.txt').exists()}"]
            exes = sorted(Path.home().glob(".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"))
            if exes:
                try:
                    out = subprocess.run(["ldd", str(exes[0])], capture_output=True, text=True, timeout=30).stdout
                    missing = [ln.split()[0] for ln in out.splitlines() if "not found" in ln]
                    lines.append("missing libraries: " + (", ".join(missing) if missing else "none"))
                except Exception as exc:
                    lines.append(f"ldd failed: {exc}")
            else:
                lines.append("Chromium not downloaded yet")
            try:
                dp = subprocess.run(["dpkg", "-s", "libglib2.0-0"], capture_output=True, text=True, timeout=10)
                lines.append("libglib2.0-0 installed: " + str("Status: install ok installed" in dp.stdout))
            except Exception:
                pass
            st.code("\n".join(lines))
    st.write(f"**Current:** `{ss.script['name']}` · {len(ss.script['steps'])} steps")
    if not playwright_ok():
        st.error("Playwright is not installed.\n\n`pip install -r requirements.txt`\n\n`playwright install chromium`")

tab_rec, tab_steps, tab_play, tab_export = st.tabs(["⏺ Record", "✏️ Steps", "▶ Replay", "📤 Export"])

# --------------------------------------------------------------------------- #
# RECORD
# --------------------------------------------------------------------------- #
with tab_rec:
    rec = ss.rec
    running = bool(rec and rec["proc"].poll() is None)

    c1, c2 = st.columns([3, 2])
    url = c1.text_input("Start URL", ss.script.get("start_url", "https://example.com"), disabled=running)
    name = c2.text_input("Script name", ss.script["name"], disabled=running)
    o1, o2, o3 = st.columns(3)
    use_chrome = o1.checkbox("Use my installed Google Chrome", False, disabled=running or remote,
                             help="Skips Playwright's bundled Chromium. Needs Chrome installed (not used in server mode).")
    mask_pw = o2.checkbox("Don't store passwords (saved as {{password}})", True, disabled=running)
    sess_files = sorted(p.stem for p in SESSIONS.glob("*.json"))
    sess_in = o3.selectbox("Start logged in from a saved session", ["(none)"] + sess_files, disabled=running)
    sess_out = st.text_input("Save the browser session (cookies/logins) after recording as", "",
                             placeholder="optional, e.g. my_account", disabled=running)

    if not running:
        if st.button("⏺ Start recording", type="primary", disabled=not playwright_ok()):
            rid = time.strftime("%Y%m%d-%H%M%S")
            out, stop, errlog = TMP / f"rec_{rid}.json", TMP / f"rec_{rid}.stop", TMP / f"rec_{rid}.log"
            live_dir = None
            if remote:  # headless browser on the server, shown inside this page
                live_dir = TMP / f"live_{rid}"
                (live_dir / "cmd").mkdir(parents=True, exist_ok=True)
                stop = live_dir / "stop"
                cmd = [sys.executable, str(BASE / "live_browser.py"), "--url", url, "--out", str(out),
                       "--live-dir", str(live_dir)]
            else:  # real browser window on this machine
                cmd = [sys.executable, str(BASE / "recorder.py"), "--url", url, "--out", str(out),
                       "--stop-file", str(stop)]
                if use_chrome:
                    cmd.append("--chrome")
            if not mask_pw:
                cmd.append("--keep-passwords")
            if sess_in != "(none)":
                cmd += ["--storage-in", str(SESSIONS / f"{sess_in}.json")]
            if sess_out.strip():
                cmd += ["--storage-out", str(SESSIONS / f"{safe_name(sess_out)}.json")]
            proc = subprocess.Popen(cmd, cwd=str(BASE), stdout=subprocess.DEVNULL, stderr=open(errlog, "w"))
            ss.rec = {"proc": proc, "out": out, "stop": stop, "err": errlog, "loaded": False,
                      "name": safe_name(name), "url": url, "live": str(live_dir) if live_dir else None}
            st.rerun()
    else:
        if rec.get("live"):
            live_controls(rec)
        else:
            st.info("A browser window is open. Use the site normally — every click, typed value, "
                    "dropdown, checkbox and Enter is captured. **Alt+click** an element to add a "
                    "'text contains' check instead of clicking it.")
        if st.button("⏹ Stop & save", type="primary"):
            rec["stop"].write_text("stop")
            try:
                rec["proc"].wait(timeout=20)
            except subprocess.TimeoutExpired:
                rec["proc"].kill()
            st.rerun()

    # recorder finished -> load its steps once
    if rec and not running and not rec["loaded"]:
        rec["loaded"] = True
        data = read_json(rec["out"], {"steps": []})
        if data["steps"]:
            set_script({"name": rec["name"], "start_url": rec["url"],
                        "variables": {"password": ""}, "steps": data["steps"]})
            save_script(ss.script)
            st.rerun()
        else:
            err = Path(rec["err"]).read_text(errors="ignore")[-1500:] if Path(rec["err"]).exists() else ""
            st.error("Nothing was recorded." + (f"\n\n```\n{err}\n```" if err else ""))
            if "error while loading shared libraries" in err:
                st.warning("Chromium is downloaded but this server is missing Linux libraries, and `packages.txt` was not "
                           "applied. Check it sits in the repo root and reboot/redeploy the app (open **Diagnose browser** "
                           "in the sidebar for details), or deploy with the included Dockerfile.")
            if "Executable doesn't exist" in err:
                st.warning("Chromium isn't installed on this machine: open **Browser setup** in the sidebar and press Install Chromium.")

    def _live():
        r = ss.rec
        if not r:
            st.caption("No recording yet.")
            return
        is_running = r["proc"].poll() is None
        if r.get("live") and is_running:
            live_view(r)
        steps = read_json(r["out"], {"steps": []})["steps"]
        st.subheader(("🔴 Recording… " if is_running else "Recorded ") + f"{len(steps)} steps")
        if steps:
            st.dataframe(
                pd.DataFrame({"#": range(1, len(steps) + 1), "action": [s["action"] for s in steps],
                              "what": [s.get("desc", "") for s in steps],
                              "value": [s.get("value", "") for s in steps]}),
                hide_index=True, height=min(400, 40 + 35 * len(steps)),
            )
        if not is_running and not r["loaded"]:
            st.rerun(scope="app")

    st.fragment(run_every=1.5 if running else None)(_live)()
    if not running and rec and rec["loaded"]:
        st.success("Saved. Go to **Steps** to edit or **Replay** to run it.")

# --------------------------------------------------------------------------- #
# STEPS
# --------------------------------------------------------------------------- #
with tab_steps:
    if not ss.script["steps"]:
        st.info("No steps yet. Record something first, or add steps below.")
    st.caption("Edit any cell. `selectors` are tried left to right (separated by `||`). "
               "Use `{{name}}` in a value to insert a variable at replay time. Tick rows and press Delete to remove steps.")
    base_df = steps_to_df(ss.script["steps"])
    edited = st.data_editor(
        base_df,
        key=f"editor_{ss.rev}",
        num_rows="dynamic",
        hide_index=False,
        column_config={
            "id": None,
            "on": st.column_config.CheckboxColumn("on", width="small", default=True),
            "action": st.column_config.SelectboxColumn("action", options=ACTIONS, required=True, width="small"),
            "selectors": st.column_config.TextColumn("selectors (fallback chain)", width="large"),
            "value": st.column_config.TextColumn("value", width="medium"),
            "timeout_s": st.column_config.NumberColumn("timeout s", min_value=1, max_value=300, width="small"),
            "tab": st.column_config.NumberColumn("tab", min_value=0, max_value=20, step=1, width="small"),
            "desc": st.column_config.TextColumn("description", width="medium"),
        },
    )

    def commit(bump=True):
        ss.script["steps"] = ensure_ids(df_to_steps(edited, ss.script["steps"]))
        if bump:
            ss.rev += 1

    b1, b2, b3, b4 = st.columns([1.2, 1, 1, 1])
    if b1.button("💾 Save changes", type="primary"):
        commit()
        save_script(ss.script)
        st.rerun()
    move_i = b2.number_input("Step #", min_value=1, max_value=max(1, len(edited)), value=1, step=1, label_visibility="collapsed")
    if b3.button("⬆ Move up"):
        commit(bump=False)
        i = int(move_i) - 1
        s = ss.script["steps"]
        if 0 < i < len(s):
            s[i - 1], s[i] = s[i], s[i - 1]
        ss.rev += 1
        save_script(ss.script)
        st.rerun()
    if b4.button("⬇ Move down"):
        commit(bump=False)
        i = int(move_i) - 1
        s = ss.script["steps"]
        if 0 <= i < len(s) - 1:
            s[i + 1], s[i] = s[i], s[i + 1]
        ss.rev += 1
        save_script(ss.script)
        st.rerun()

    with st.expander("➕ Add a step"):
        a1, a2 = st.columns([1, 3])
        act = a1.selectbox("Action", ACTIONS, index=ACTIONS.index("wait_for"))
        sel = a2.text_input("Selector(s)", placeholder='css=#login  ||  role=button[name="Sign in"]')
        v1, v2 = st.columns([3, 1])
        val = v1.text_input("Value", placeholder="URL / text / key / seconds / {{variable}}")
        pos = v2.number_input("Insert at #", min_value=1, max_value=len(edited) + 1, value=len(edited) + 1)
        st.caption("goto: URL · wait: seconds · press: key like `Enter` · assert_text: expected text · "
                   "wait_url / assert_url: part of the URL · upload: file path (use `;` for several).")
        if st.button("Add step"):
            commit(bump=False)
            step = new_step(act, [x.strip() for x in sel.split("||") if x.strip()], val, desc=f"{act} {val or sel}".strip())
            ss.script["steps"].insert(int(pos) - 1, step)
            ss.rev += 1
            save_script(ss.script)
            st.rerun()

# --------------------------------------------------------------------------- #
# REPLAY
# --------------------------------------------------------------------------- #
with tab_play:
    run = ss.run
    playing = bool(run and run["proc"].poll() is None)

    st.subheader("Options")
    p1, p2, p3, p4 = st.columns(4)
    browser = p1.selectbox("Browser", ["chromium", "firefox", "webkit"], disabled=playing)
    headless = p2.checkbox("Headless (no window)", True if remote else False, disabled=playing or remote,
                           help="Always on in server mode (there is no screen).")
    chrome = p3.checkbox("Use installed Google Chrome", False, disabled=playing or remote or browser != "chromium")
    chrome = chrome and not remote and browser == "chromium"  # server mode always uses the bundled Chromium
    stop_err = p4.checkbox("Stop on first failure", True, disabled=playing)
    q1, q2, q3, q4 = st.columns(4)
    timeout = q1.number_input("Wait per step (s)", 1, 300, 15, disabled=playing,
                              help="How long to wait for an element to appear / become clickable.")
    retries = q2.number_input("Retries per step", 0, 5, 1, disabled=playing)
    type_delay = q3.number_input("Typing delay (ms/char)", 0, 500, 0, disabled=playing,
                                 help="0 = instant fill. Use 30-80 for sites that watch keystrokes.")
    wait_after = q4.number_input("Pause after each step (ms)", 0, 10000, 0, disabled=playing)
    r1, r2, r3 = st.columns(3)
    idle = r1.checkbox("Wait for network idle after each step", False, disabled=playing)
    hold = r2.number_input("Keep window open at end (s)", 0, 600, 0, disabled=playing or headless or remote)
    sess_files = sorted(p.stem for p in SESSIONS.glob("*.json"))
    sess_in_play = r3.selectbox("Start logged in from session", ["(none)"] + sess_files, disabled=playing, key="play_sess")

    st.markdown("**Variables** — replace `{{name}}` in step values (kept out of saved run files)")
    vars_df = pd.DataFrame(list((ss.script.get("variables") or {}).items()), columns=["name", "value"])
    vars_ed = st.data_editor(vars_df, num_rows="dynamic", key=f"vars_{ss.rev}",
                             hide_index=True, disabled=playing)
    variables = {str(r["name"]).strip(): ("" if pd.isna(r["value"]) else str(r["value"]))
                 for _, r in vars_ed.iterrows() if isinstance(r["name"], str) and r["name"].strip()}

    if not playing:
        if st.button("▶ Run script", type="primary", disabled=not ss.script["steps"] or not playwright_ok()):
            ss.script["variables"] = {k: "" for k in variables}  # never persist secret values
            save_script(ss.script)
            rid = time.strftime("%Y%m%d-%H%M%S")
            run_dir = RUNS / rid
            run_dir.mkdir(parents=True, exist_ok=True)
            vars_file = TMP / f"vars_{rid}.json"
            vars_file.write_text(json.dumps(variables), encoding="utf-8")
            log = run_dir / "log.jsonl"
            cmd = [sys.executable, str(BASE / "player.py"), "--script", str(SCRIPTS / f"{ss.script['name']}.json"),
                   "--log", str(log), "--run-dir", str(run_dir), "--vars-file", str(vars_file),
                   "--browser", browser, "--timeout", str(timeout), "--retries", str(retries),
                   "--type-delay", str(type_delay), "--wait-after", str(wait_after), "--hold", str(hold)]
            if headless or remote:
                cmd.append("--headless")
            if remote:
                cmd += ["--live-shot", str(run_dir / "live.jpg")]
            if chrome:
                cmd.append("--chrome")
            if idle:
                cmd.append("--networkidle")
            if not stop_err:
                cmd.append("--continue-on-error")
            if sess_in_play != "(none)":
                cmd += ["--storage-in", str(SESSIONS / f"{sess_in_play}.json")]
            errlog = run_dir / "player.err"
            proc = subprocess.Popen(cmd, cwd=str(BASE), stdout=subprocess.DEVNULL, stderr=open(errlog, "w"))
            ss.run = {"proc": proc, "log": log, "dir": run_dir, "err": errlog,
                      "steps": [dict(s) for s in ss.script["steps"]], "final": False, "remote": remote}
            st.rerun()
    else:
        if st.button("⏹ Stop run"):
            run["proc"].terminate()
            st.rerun()

    def _render_run():
        r = ss.run
        if not r:
            st.caption("No runs yet.")
            return
        is_running = r["proc"].poll() is None
        status = {}
        done_flag, failures = False, 0
        if Path(r["log"]).exists():
            for line in Path(r["log"]).read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("status") == "done":
                    done_flag, failures = True, e.get("failures", 0)
                elif "i" in e:
                    status[e["i"]] = e
        steps = r["steps"]
        n_done = sum(1 for e in status.values() if e["status"] in ("ok", "failed", "skipped"))
        st.progress(n_done / max(1, len(steps)))
        if is_running:
            st.write("⏳ **Running…**")
        elif done_flag and not failures:
            st.success(f"Finished: all {len(steps)} steps passed.")
        elif done_flag:
            st.error(f"Finished with {failures} failed step(s).")
        else:
            err = Path(r["err"]).read_text(errors="ignore")[-1500:] if Path(r["err"]).exists() else ""
            st.error("The run stopped before finishing." + (f"\n\n```\n{err}\n```" if err.strip() else ""))
        live_img = r["dir"] / "live.jpg"
        if r.get("remote") and live_img.exists():
            try:
                st.image(Image.open(live_img).convert("RGB"), caption="Live view (updates after every step)")
            except Exception:
                pass
        rows = []
        for i, s in enumerate(steps):
            e = status.get(i, {})
            rows.append({"": STATUS_ICON.get(e.get("status", "pending"), "·"), "#": i + 1, "action": s["action"],
                         "what": s.get("desc", ""), "ms": e.get("ms"), "detail": e.get("msg", "")})
        st.dataframe(pd.DataFrame(rows), hide_index=True,
                     height=min(520, 40 + 35 * max(1, len(rows))))
        for e in status.values():
            if e.get("status") == "failed" and e.get("shot") and (r["dir"] / e["shot"]).exists():
                with st.expander(f"Screenshot at failure — step {e['i'] + 1}", expanded=True):
                    st.image(str(r["dir"] / e["shot"]))
        if not is_running and not r["final"]:
            r["final"] = True
            st.rerun(scope="app")

    st.subheader("Run")
    st.fragment(run_every=1.0 if playing else None)(_render_run)()

# --------------------------------------------------------------------------- #
# EXPORT
# --------------------------------------------------------------------------- #
with tab_export:
    st.write("Turn the script into a standalone Playwright (Python) file you can run anywhere, "
             "or download the JSON to share / back up.")
    code = export_python(ss.script)
    d1, d2 = st.columns(2)
    d1.download_button("⬇ Download .py", code, file_name=f"{ss.script['name']}.py", mime="text/x-python")
    d2.download_button("⬇ Download .json", json.dumps(ss.script, indent=2),
                       file_name=f"{ss.script['name']}.json", mime="application/json")
    st.code(code, language="python")
