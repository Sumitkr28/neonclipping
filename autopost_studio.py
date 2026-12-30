"""Thumbnails from YouTube Studio's Gemini ("Get suggestions" -> "Design Your Thumbnail"): the user's choice.

YouTube has no API for these suggestions, so this drives a separate Chrome (its own profile on D:, signed in
once by the user; never by this code) over Chrome's local DevTools port: open the Short's edit page, click
"Get suggestions", wait for Gemini's designs, download its first one. autopost then sets it with the API.
"""
import base64
import json
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

PORT = 9222
PROFILE = r"D:\DevCache\chrome-studio"
CHROME = r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
WAIT_DESIGNS = 480  # seconds: Gemini says "this might take a few minutes"

FIND_BUTTON = """(() => { const b = [...document.querySelectorAll('button')]
  .find(e => (e.innerText || '').trim() === 'Get suggestions'); if (!b) return false; b.click(); return true; })()"""
DESIGNS = """(async () => { const panel = [...document.querySelectorAll('img')]
  .filter(i => i.getBoundingClientRect().x > 1000 && i.getBoundingClientRect().width > 100);
  for (const i of panel) { i.scrollIntoView({block: 'center'}); await new Promise(r => setTimeout(r, 600)); }  // lazy images
  return [...document.querySelectorAll('img')].filter(i => i.src.includes('file_downloads')).map(i => i.src); })()"""
FETCH = """(async (src) => { const u = new Uint8Array(await (await fetch(src, {credentials: 'include'})).arrayBuffer());
  let s = ''; for (let k = 0; k < u.length; k += 32768) s += String.fromCharCode(...u.subarray(k, k + 32768));
  return btoa(s); })"""


class StudioError(Exception):
    pass


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def ensure_chrome(port: int = PORT, launch=subprocess.Popen, profile: str = PROFILE) -> None:
    """Start the Studio Chrome (minimised, its own D: profile) when it is not running. The story channel uses the
    second Gemini account's Chrome (port 9223, its own profile)."""
    if _port_open(port):
        return
    launch([CHROME, f"--remote-debugging-port={port}", "--remote-allow-origins=http://127.0.0.1",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--start-minimized", "about:blank"])
    for _ in range(90):  # 31 Dec: 30 s was too short while a film render kept the laptop at 100%
        if _port_open(port):
            return
        time.sleep(1)
    raise StudioError("the Studio Chrome did not start")


REPLY_WAIT = 120  # seconds one DevTools command may take (a clip download inside the page is the longest)

try:
    from websocket import WebSocketTimeoutException as websocket_timeout
except ImportError:  # websocket-client missing: Page() fails with its own message
    websocket_timeout = TimeoutError


class Page:
    """One Chrome tab over the DevTools protocol (websocket-client, already installed with yt-dlp)."""

    def __init__(self, port: int = PORT):
        import websocket
        tabs = [t for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5))
                if t["type"] == "page"]
        tab = next((t for t in tabs if "studio.youtube.com" in t["url"]), None)
        if not tab:  # never borrow another tab: the mythology maker drives its own Gemini tab in this Chrome
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
            tab = json.load(urllib.request.urlopen(req, timeout=60))
        self.ws, self.n = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=90,
                                                      suppress_origin=True), 0

    def send(self, method: str, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        end = time.monotonic() + REPLY_WAIT
        while True:
            # 22 Dec: a reply that never came froze a whole run (it held the run lock for good): give up and say where
            left = end - time.monotonic()
            if left <= 0:
                raise StudioError(f"{method}: Chrome gave no reply in {REPLY_WAIT} s")
            self.ws.settimeout(min(left, 90))
            try:
                m = json.loads(self.ws.recv())
            except websocket_timeout:
                raise StudioError(f"{method}: Chrome gave no reply in {REPLY_WAIT} s") from None
            if m.get("id") == self.n:
                if "error" in m:
                    raise StudioError(f"{method}: {m['error'].get('message')}")
                return m.get("result", {})

    def eval(self, js: str, arg=None):
        expr = f"({js})({json.dumps(arg)})" if arg is not None else js
        r = self.send("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]  # "Uncaught" alone says nothing: add the exception's own message
            raise StudioError(f"page script failed: {d.get('text')} {(d.get('exception') or {}).get('description', '')[:200]}".strip())
        return r.get("result", {}).get("value")

    def close(self):
        self.ws.close()


ACCOUNTS = (0, 1, 2, 3)  # Google accounts signed in to the Studio Chrome (each channel's owner may differ)
OOPS = "(document.body?.innerText || '').includes('Oops, something went wrong')"  # body is null mid-load


def open_video(page, video_id: str, sleep, ready_js: str) -> None:
    """Open the Short's Studio page as whichever signed-in account owns it (GTA 6 and the mythology channel
    belong to different Google accounts): try ?authuser=0,1,2,3 until `ready_js` finds what it needs."""
    for au in ACCOUNTS:
        page.send("Page.navigate", url=f"https://studio.youtube.com/video/{video_id}/edit?authuser={au}")
        for _ in range(15):  # the edit page builds itself after load
            sleep(2)
            try:
                href, ready, oops = page.eval("location.href"), page.eval(ready_js), page.eval(OOPS)
            except StudioError:
                continue  # mid-navigation ("target navigated", no body yet): not ready, look again
            if "accounts.google.com" in (href or ""):
                raise StudioError("the Studio Chrome is signed out: open it and sign in again")
            if ready:
                return
            if oops:
                break  # this account does not own the video: next one
    raise StudioError("no signed-in account in the Studio Chrome can open this video")


def gemini_designs(video_id: str, folder: Path, page=None, sleep=time.sleep, wait: int = WAIT_DESIGNS) -> list[Path]:
    """All of Gemini's thumbnail designs for the Short (usually 3), saved in `folder` as <video>_<n>.png."""
    own = page is None
    if own:
        ensure_chrome()
        page = Page()
    try:
        page.send("Emulation.setDeviceMetricsOverride", width=1800, height=1000, deviceScaleFactor=1, mobile=False)
        open_video(page, video_id, sleep, FIND_BUTTON)
        designs, first = [], None
        for n in range(max(1, wait // 10)):  # images arrive one by one, sometimes minutes apart
            sleep(10)
            designs = list(dict.fromkeys(page.eval(DESIGNS) or []))
            first = n if designs and first is None else first
            if len(designs) >= 3 or (first is not None and n - first >= 12):  # ~2 min more for the rest
                break
        if not designs:
            raise StudioError("Gemini sent no thumbnail designs in time")
        folder.mkdir(parents=True, exist_ok=True)
        out = []
        for n, src in enumerate(dict.fromkeys(designs), 1):
            path = folder / f"{video_id}_{n}.png"
            path.write_bytes(base64.b64decode(page.eval(FETCH, src)))
            out.append(path)
        return out
    finally:
        if own:
            page.close()


GAME_TITLE = "Grand Theft Auto VI"
SHOW_MORE = """(() => { const b = [...document.querySelectorAll('button, ytcp-button')]
  .find(e => (e.innerText || '').trim() === 'Show more'); if (b) b.click(); return !!b; })()"""
GAME_INPUT = """(() => { const all = []; const walk = r => { for (const e of r.querySelectorAll('input')) all.push(e);
  for (const e of r.querySelectorAll('*')) if (e.shadowRoot) walk(e.shadowRoot); }; walk(document);
  const i = all.find(e => /game title/i.test(e.getAttribute('aria-label') || '') ||
    /game title/i.test((e.closest('[label]') || {}).getAttribute?.('label') || ''));
  if (!i) return null; i.scrollIntoView({block: 'center'}); i.focus(); i.select && i.select();
  const r = i.getBoundingClientRect(); return {value: i.value, x: r.x + 30, y: r.y + r.height / 2}; })()"""
PICK_GAME = """((name) => { const opt = [...document.querySelectorAll('tp-yt-paper-item, [role=option], ytcp-text-menu li, li')]
  .find(e => (e.innerText || '').trim().startsWith(name)); if (!opt) return false; opt.click(); return true; })"""
SAVE = """(() => { const b = [...document.querySelectorAll('button, ytcp-button')]
  .find(e => (e.innerText || '').trim() === 'Save' && !e.disabled && e.getAttribute('aria-disabled') !== 'true');
  if (!b) return false; b.click(); return true; })()"""


def set_game_title(video_id: str, page=None, sleep=time.sleep, name: str = GAME_TITLE) -> str:
    """Studio's "Game title" for the Short (no API field exists): 'set', 'already' or raises StudioError."""
    own = page is None
    if own:
        ensure_chrome()
        page = Page()
    try:
        page.send("Emulation.setDeviceMetricsOverride", width=1800, height=1000, deviceScaleFactor=1, mobile=False)
        open_video(page, video_id, sleep, SHOW_MORE)
        field = None
        for _ in range(10):
            sleep(1.5)
            field = page.eval(GAME_INPUT)
            if field:
                break
        if not field:
            raise StudioError("no 'Game title' field (is the category Gaming?)")
        if field["value"].strip() == name:
            return "already"
        page.send("Input.dispatchMouseEvent", type="mousePressed", x=field["x"], y=field["y"], button="left", clickCount=3)
        page.send("Input.dispatchMouseEvent", type="mouseReleased", x=field["x"], y=field["y"], button="left", clickCount=3)
        page.send("Input.insertText", text=name)
        for _ in range(10):  # Studio only keeps a game picked from its list
            sleep(1.5)
            if page.eval(PICK_GAME, name):
                break
        else:
            raise StudioError(f"Studio did not offer '{name}' in its game list")
        sleep(1.5)
        if not page.eval(SAVE):
            raise StudioError("the Save button stayed disabled")
        sleep(4)
        return "set"
    finally:
        if own:
            page.close()


def close_chrome(port: int = PORT, sleep=time.sleep) -> bool:
    """Close the Studio Chrome (user: close the browser when the task is done). False if it was not running."""
    if not _port_open(port):
        return False
    for _ in range(7):  # a tab closed a moment ago is still listed for a while (12 Dec: browsers were left open)
        tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5))
        if not any(t.get("type", "page") == "page" and "gemini.google.com" in t.get("url", "") for t in tabs):  # 22 Dec: Google's hidden cookie iframe names gemini in its URL and kept Chrome open
            break
        sleep(0.5)
    else:
        return False  # a mythology Short is being made in this browser right now: leave it open
    import websocket
    url = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5))["webSocketDebuggerUrl"]
    ws = websocket.create_connection(url, timeout=10, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
    finally:
        ws.close()
    return True
