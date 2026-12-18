import ctypes
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import base64
import urllib.parse
import urllib.request
import urllib.error
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date as date_cls, datetime, timedelta, timezone

try:
    import webview
except ImportError:
    webview = None  # headless server (PT_HEADLESS): Flask only, no windows
from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_from_directory

import storage
import schedule
import aggregator
import coach
import photo_judge
import ntag
import qr_judge
import daybook
from aggregator import (fetch_gcal, fetch_sheets, fetch_sheets_tab,
                        sheets_set_done)

# THE DATA DIR. Everything the user owns — config.json, tracker.db, backups/,
# logs/ — is cwd-relative (storage.py's DB_PATH / BACKUPS_DIR), so
# the data dir IS the working directory and PT_DATA_DIR is how you move it.
#
# It applies in every mode, not just frozen, and that is what lets the code
# live in its own repo with the data OUTSIDE it:
#
#     workspace/            <- PT_DATA_DIR: tracker.db, logs/, config.json
#     └── ef-exobrain/      <- the repo. Holds no data, so none can be committed.
#
# Unset = cwd, which is the old behaviour (run from the repo, data lands
# beside it). The frozen exe additionally needs a FALLBACK, because cwd is
# unreliable there: double-clicking, a pinned exe or a Start-menu launch all
# set cwd to the install folder, which silently forks an empty second database.
_DEFAULT_DATA_DIR = os.path.join(os.path.expanduser('~'), 'Documents', 'ef-exobrain')
# Where the CODE is, fixed before any chdir. Anything shipped with the repo
# (inbox-hotkey/) must be addressed from here; anything the user owns is
# cwd-relative and follows PT_DATA_DIR.
_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
_data_dir = os.environ.get('PT_DATA_DIR')
if getattr(sys, 'frozen', False) and not (_data_dir and os.path.isdir(_data_dir)):
    _data_dir = _DEFAULT_DATA_DIR
if _data_dir:
    if not os.path.isdir(_data_dir):
        os.makedirs(_data_dir, exist_ok=True)
    os.chdir(_data_dir)
if getattr(sys, 'frozen', False):
    app = Flask(__name__,
                template_folder=os.path.join(sys._MEIPASS, 'templates'),
                static_folder=os.path.join(sys._MEIPASS, 'static'))
else:
    app = Flask(__name__)
# A PT_SERVER client owns no database — everything lives on the server.
# The timezone lever goes on HERE, immediately after the db exists and long
# before anything dates anything: the daybook/backup thread starts further
# down this file and used to run 58 lines ahead of the lever, filing today
# under the OS zone at every startup.
if not os.environ.get('PT_SERVER'):
    storage.init_db()
    storage.apply_timezone()
try:
    with open('config.json') as f:
        config = json.load(f)
except (FileNotFoundError, json.JSONDecodeError):
    config = {}


# Server-side config is WRITABLE from the app, one key at a time. It used to be
# editable only over ssh, which meant a value the settings panel is responsible
# for could only be set from a terminal — so it never got set. Written 0600 via
# a temp file + replace, so a crash mid-write can't leave a truncated config
# that takes the whole app down on the next start. Values are never read BACK
# out to a client: write-only is the property that matters for a secret, and it
# is the reading that had to stay impossible, not the writing.
def _config_file():
    # The file as it is NOW, not the module's copy: another process (or another
    # session) may have written a key since this one started, and merging into
    # a stale dict would drop it.
    try:
        with open('config.json') as f:
            return json.load(f) or {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _update_config(values):
    global config
    try:
        with open('config.json') as f:
            current = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        current = {}
    current.update(values)
    tmp = 'config.json.tmp'
    with open(tmp, 'w') as f:
        json.dump(current, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, 'config.json')
    config = current
    return current


# Where a gate's SCAN URL points. The judge and the scan server both live on
# this box now, and qr_scan_server writes the qr_scan rows qr_judge reads — so a
# link built from the old Worker host would log a scan into a database nothing
# judges. `qr_worker_url` stays as the fallback so an unmigrated config.json
# keeps rendering a link at all.
# A FUNCTION, not a constant (2026-08-16): config.json is editable from the
# app now, and a value frozen at import would mean "saved" but not "in force"
# until the next restart — the exact confusion the panel is meant to remove.
def _gate_scan_url():
    return config.get('gate_scan_url') or config.get('qr_worker_url', '')


# THE STABLE LINK, and nobody should have to type it.
#
# The address the app is REACHED at is not the one this request arrived on:
# the desktop window is 127.0.0.1 and cannot know the tailnet name, which is
# exactly the moment you want to send the link to a phone or an iPad. Three
# sources, most-authoritative first:
#
#   1. config app_url  — an explicit override, for when the other two are
#                        wrong (a custom domain, a reverse proxy).
#   2. LEARNED         — any request that actually arrived on a *.ts.net host
#                        proves that host reaches this app. Free, and correct
#                        by construction. Recorded the first time it differs.
#   3. DETECTED        — `tailscale status --json` on the box. Cached in the
#                        settings table once it answers, so the subprocess
#                        runs at most once per install rather than per read.
_TAILNET_HOST = re.compile(r'^[A-Za-z0-9._-]+\.ts\.net$')


def _app_url_ranked():
    """(url, source), best first. HTTPS beats detection beats plain http.

    A learned https URL is the `tailscale serve` address — the good one, and a
    SECURE CONTEXT, which the service worker needs. A learned http one is
    real too (the app also answers on :5000 over the tailnet) but it is the
    lesser link, so detection outranks it.
    """
    explicit = (config.get('app_url') or '').strip().rstrip('/')
    if explicit:
        return explicit, 'set in Connections'
    known = storage.get_settings()
    seen = (known.get('app_url_seen') or '').rstrip('/')
    found = (known.get('app_url_detected') or '').rstrip('/')
    if seen.startswith('https://'):
        return seen, 'seen in use'
    if found:
        return found, 'from tailscale'
    if seen:
        return seen, 'seen in use'
    return '', ''


def _app_url():
    return _app_url_ranked()[0]


def _app_url_source():
    return _app_url_ranked()[1]


# Every request lends its connections again instead of reopening them
# (storage.conn_scope); the teardown, which runs whatever happened, closes them.
@app.before_request
def _open_conn_scope():
    g.conn_scope = storage.conn_scope()
    g.conn_scope.__enter__()


@app.teardown_request
def _close_conn_scope(exc):
    scope = g.pop('conn_scope', None)
    if scope is not None:
        scope.__exit__(None, None, None)


@app.before_request
def _learn_app_url():
    # A request that ARRIVED here proves its host reaches this app. Only a
    # tailnet name is worth keeping — 127.0.0.1 and a bare LAN IP are not
    # links another device can use — and only when it changes, so this is a
    # read of already-cached settings on the hot path and nothing more.
    host = (request.host or '').split(':')[0]
    if not _TAILNET_HOST.match(host):
        return
    url = f'{request.scheme}://{request.host}'.rstrip('/')
    if storage.get_settings().get('app_url_seen') != url:
        storage.set_setting('app_url_seen', url)


def _detect_app_url():
    """Ask tailscale for this machine's name. Cached once it answers."""
    if storage.get_settings().get('app_url_detected'):
        return
    exe = shutil.which('tailscale')
    if not exe:
        return
    try:
        out = subprocess.run([exe, 'status', '--json'], capture_output=True,
                             text=True, timeout=5)
        name = (json.loads(out.stdout).get('Self') or {}).get('DNSName') or ''
    except Exception:
        return                      # not installed, not up, not our problem
    name = name.strip().rstrip('.')
    if _TAILNET_HOST.match(name):
        # https, because that is what `tailscale serve` publishes and what the
        # service worker needs — a secure context.
        storage.set_setting('app_url_detected', f'https://{name}')
# qr_todo_node_ids is retired: QR judgment is presence-only since the daily
# to-do list was removed (2026-08). Left unread so old config.json files with
# the key still load.

_SEED_PALETTE = [
    '#d9a3a8', '#d9b48f', '#d8cb96', '#adc9a0', '#93cbb4',
    '#8fc6cf', '#98b9dd', '#a9a9dd', '#c3a6d8', '#d5a3c8',
]


def _seed_calendars():
    if storage.get_calendar_sources():
        return
    i = 0
    for k, v in config.items():
        if k.endswith('_ical_url') and v:
            name = k[:-len('_ical_url')].replace('_', ' ').strip().title() or 'Calendar'
            storage.create_calendar_source(name, v, _SEED_PALETTE[i % len(_SEED_PALETTE)])
            i += 1


if not os.environ.get('PT_SERVER'):
    _seed_calendars()


def _parse_ts(ts):
    dt = datetime.fromisoformat(ts.replace('Z', '+00:00').replace(' ', 'T'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _touch_and_sync_inbox():
    storage.touch_inbox()


# A DOCUMENT NAMES ITS FILES BY THEIR CONTENT (2026-12-01): every /static/ link
# in a template goes out as `?v=<hash of the file>`, so a file that changed is a
# different address and one that did not is never asked for again — on a phone
# that was three round trips before the first paint. sw.js keeps a document
# and exactly the files it names.
_STATIC_REF = re.compile(r'"/static/([\w.-]+\.(?:css|js))"')
_static_stamps = {}


def _static_stamp(name):
    path = os.path.join(app.static_folder, name)
    try:
        st = os.stat(path)
    except OSError:
        return None
    seen = _static_stamps.get(name)
    if not seen or seen[0] != (st.st_mtime_ns, st.st_size):
        with open(path, 'rb') as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:12]
        seen = _static_stamps[name] = ((st.st_mtime_ns, st.st_size), digest)
    return seen[1]


def _document(template):
    return _STATIC_REF.sub(lambda m: '"/static/%s?v=%s"' % (m.group(1), _static_stamp(m.group(1))),
                           render_template(template))


@app.route('/')
def index():
    return _document('index.html')


# EVERY PAGE HAS A PATH (2026-10-01, Quentin's instruction): /calendar,
# /projects, /lists/12, /settings/areas, /run/3 … are the same static shell;
# app.js reads the path and opens that page. Still no data in the template —
# the path is only an address.
APP_PAGES = ('coach', 'now', 'calendar', 'horizons', 'projects', 'lists', 'tracking', 'social',
             'settings', 'run', 'clarify')


@app.route('/<any(%s):page>' % ', '.join(APP_PAGES))
@app.route('/<any(%s):page>/<path:rest>' % ', '.join(APP_PAGES))
def app_page(page, rest=None):
    return _document('index.html')


# THE LOG LEFT THIS APP (2026-10-06, Quentin's instruction): logs and
# dangerous writing live in ef-writing now. An old /log address lands on Now.
@app.route('/log')
@app.route('/log/<path:rest>')
def old_log_page(rest=None):
    return redirect('/now')


@app.route('/panel')
def panel():
    return _document('panel.html')


# THE GATES DASHBOARD (2026-09-29, Quentin's instruction): the one place a
# gate is configured, moved on its day and armed. Its own document and its own
# gates.js, touching none of app.js — the panel's arrangement. Since
# 2026-10-05 (Quentin: put Gates into Settings, no Gates tab) it is MOUNTED in
# Settings → Gates as a frame (`?embed=1`), still the one editor; a bare
# /gates is an old address and lands there.
@app.route('/gates')
def gates_dashboard():
    if not request.args.get('embed'):
        return redirect('/settings/qr')
    return _document('gates.html')


# A BARE CAPTURE PAGE (2026-09-29, Quentin's instruction): one text field, and
# Enter puts what is in it into the inbox — the global bar's capture, alone.
@app.route('/inbox')
def inbox_page():
    return _document('inbox.html')


# Both files live in static/ but are served from the ROOT, and both have to be.
# A service worker's scope is its own path, so one served from /static/ could
# only ever control /static/* — never the app. A manifest's scope defaults to
# its directory, and start_url '/' must sit inside it.
@app.route('/sw.js')
def service_worker():
    return send_from_directory(app.static_folder, 'sw.js')


@app.route('/manifest.webmanifest')
def manifest():
    return send_from_directory(app.static_folder, 'manifest.webmanifest')


# pywebview's WebKit cache can serve stale app.js/style.css across app
# restarts, which makes fresh code invisible. no-cache forces revalidation
# (304s keep it fast locally) on the two shells and everything static.
@app.after_request
def _no_stale_static(resp):
    if (request.path in ('/', '/panel', '/gates', '/inbox', '/sw.js', '/manifest.webmanifest')
            or request.path.startswith('/static/')
            or request.path.strip('/').split('/')[0] in APP_PAGES):
        resp.headers['Cache-Control'] = 'no-cache'
    # A stamped address never changes meaning, so it is never asked again. An
    # OLD stamp is answered with today's file and stays no-cache: keeping it
    # would be new code under an old document's name.
    stamp = request.args.get('v') if request.path.startswith('/static/') else None
    if stamp and resp.status_code in (200, 304) and stamp == _static_stamp(request.path[8:]):
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return resp


# Nothing in front of Flask compresses (`tailscale serve` is a plain proxy), so
# every deploy made the phone re-download app.js + style.css raw: 1.14 MB, 333 KB
# gzipped. A static file is compressed once per version (its ETag), never per
# request — app.js alone costs ~30ms. A generator Response (is_streamed without
# direct_passthrough) is left alone: reading it here would drain the stream.
_GZIP_TYPES = ('text/', 'application/javascript', 'application/json', 'application/manifest+json')
_gzip_static = {}


@app.after_request
def _gzip(resp):
    if (resp.status_code != 200 or 'Content-Encoding' in resp.headers
            or 'gzip' not in request.headers.get('Accept-Encoding', '')
            or not resp.mimetype.startswith(_GZIP_TYPES)
            or (resp.is_streamed and not resp.direct_passthrough)):
        return resp
    etag = resp.headers.get('ETag')
    cached = _gzip_static.get(request.path)
    if etag and cached and cached[0] == etag:
        body = cached[1]
        close = getattr(resp.response, 'close', None)
        if close:
            resp.call_on_close(close)
    else:
        resp.direct_passthrough = False
        raw = resp.get_data()
        if len(raw) < 1024:
            return resp
        body = gzip.compress(raw, compresslevel=6, mtime=0)
        if etag and request.path.startswith('/static/'):
            _gzip_static[request.path] = (etag, body)
    resp.direct_passthrough = False
    resp.set_data(body)
    resp.headers['Content-Encoding'] = 'gzip'
    resp.vary.add('Accept-Encoding')
    return resp


# AN ASSISTANT CAN DO WHAT THE INTERFACE CAN (2026-10-21, Quentin's
# instruction, replacing "deadlines and blocks, and nothing else" of
# 2026-09-29/30). The Claude Code tools (mcp/gates_mcp.py, mcp/blocks_mcp.py,
# mcp/app_mcp.py) mark every request `X-QPA-Actor: assistant` and say why in
# `X-QPA-Reason`, and every marked write is LOGGED (Settings -> AI changes),
# refusals included. There is no allowlist: the assistant walks the same doors
# the interface does, so it meets the same rules there — what stops anyone
# dodging a gate applies to everyone: easings wait 24h, nothing loosens within
# 24h of a close, a judged day is frozen.
def _is_assistant_write():
    return (request.headers.get('X-QPA-Actor') == 'assistant'
            and request.method not in ('GET', 'HEAD', 'OPTIONS'))


@app.after_request
def _assistant_log(resp):
    if _is_assistant_write():
        storage.log_assistant_change(
            request.method, request.path, request.get_data(as_text=True)[:4000] or None,
            urllib.parse.unquote(request.headers.get('X-QPA-Reason') or '')[:1000] or None,
            resp.status_code)
    return resp


# ONE ROUND TRIP FOR A SURFACE'S READS (2026-11-16, Quentin's instruction:
# dramatically improve performance). Launch asks ~28 reads at once; a browser
# runs six to a server at a time, so on a phone each extra wave is another
# trip over the tailnet. batchGets (common.js) sends them as ONE GET of this
# route, and each is answered by the app itself — the same route, the same
# hooks, the same connection scope (nested, so every part shares this
# request's connections) — so nothing here knows what any of them means.
# Reads only: GET, and only /api/. A part that fails says its own status;
# the client falls back to asking it alone.
BATCH_MAX = 60


@app.route('/api/batch')
def get_batch():
    out = {}
    for path in request.args.getlist('p')[:BATCH_MAX]:
        if not path.startswith('/api/') or path.startswith('/api/batch'):
            out[path] = {'status': 400, 'body': ''}
            continue
        try:
            with app.test_request_context(path, method='GET'):
                resp = app.full_dispatch_request()
                out[path] = {'status': resp.status_code, 'body': resp.get_data(as_text=True)}
        except Exception:
            out[path] = {'status': 500, 'body': ''}
    return jsonify(out)


@app.route('/api/assistant/changes')
def assistant_changes():
    return jsonify(storage.get_assistant_changes())


# Set in __main__ once the windows exist. The global hotkeys drive the panel
# through _panel_window (no focus steal), and a panel edit refreshes the main
# window through _main_window so its to-do view updates immediately.
_panel_window = None
_main_window = None
MAIN_TITLE = 'Productivity Tracker'


@app.route('/api/panel/switch', methods=['POST'])
def panel_switch():
    if _panel_window and not _panel_toggled_off():
        _panel_window.evaluate_js('npOpenSwitch()')
    return '', 204


@app.route('/api/panel/interrupted', methods=['POST'])
def panel_interrupted():
    if _panel_window and not _panel_toggled_off():
        _panel_window.evaluate_js('npMarkInterrupted()')
    return '', 204


# On Windows the Ctrl+Alt+M hide is a pure AHK WinHide/WinShow; on Mac there is
# no per-window hide from outside the process, so Hammerspoon posts here and
# the panel hides itself for 10 seconds instead. A toggled-off panel stays off:
# the 10s re-show must not resurrect it.
@app.route('/api/panel/hide', methods=['POST'])
def panel_hide():
    if _panel_window and not _panel_toggled_off():
        _panel_window.hide()
        threading.Timer(10, lambda: None if _panel_off() else _panel_show()).start()
    return '', 204


def _panel_toggled_off():
    return storage.get_settings().get('panel_hidden') == '1'


# Off is off, in BOTH modes: local reads the setting, client mode owns no db and
# tracks it in memory (mirrored from the server at launch and on every toggle).
def _panel_off():
    return _client_panel_hidden if _CLIENT_SERVER else _panel_toggled_off()


# A RESIZE UNHIDES THE WINDOW (2026-08-16). pywebview's WinForms resize() calls
# SetWindowPos with 0x0040 = SWP_SHOWWINDOW, so every set_height was also a
# show. The panel keeps polling while it is switched off — that is deliberate,
# it is what makes it current the moment it comes back — and any content change
# alters its measured height, so an off panel resurrected itself minutes later
# while the setting still said off and the UI still said "panel off". The
# height is remembered instead and applied when it is genuinely shown.
_panel_pending_height = None


def _panel_show():
    global _panel_pending_height
    _panel_window.show()
    if _panel_pending_height is not None:
        _panel_window.resize(320, _panel_pending_height)
        _panel_pending_height = None


# The persistent on/off switch, unlike Ctrl+Alt+M's 10-second hide. The setting
# survives restarts: __main__ creates the panel window hidden when it is set.
@app.route('/api/panel/toggle', methods=['POST'])
def panel_toggle():
    hidden = not _panel_toggled_off()
    storage.set_setting('panel_hidden', '1' if hidden else '0')
    if _panel_window:
        if hidden:
            _panel_window.hide()
        else:
            _panel_show()
    return jsonify({'hidden': hidden})


@app.route('/api/panel/saved', methods=['POST'])
def panel_saved():
    if _main_window:
        _main_window.evaluate_js('refreshTodoNow()')
    return '', 204


# PRIVACY MODE (2026-09-16, Quentin's instruction): the app washes out to a
# quarter of its contrast so the person behind you cannot read it.
#
# The state lives in the two DOCUMENTS — one class on <html>, the theme's own
# idiom — and NOTHING is stored: it is a fact about the room, not about the
# day, so a restart must never come up grey with nobody remembering why. This
# route exists only because there are two windows: whichever one flipped says
# `on` and the other follows, down the road the global hotkeys already drive
# the panel with. A body-less POST is the GLOBAL hotkey, which knows no state
# and means "toggle" — which is the only reason the flag below exists.
_privacy_on = False


@app.route('/api/panel/privacy', methods=['POST'])
def panel_privacy():
    global _privacy_on
    body = request.get_json(silent=True) or {}
    _privacy_on = (not _privacy_on) if body.get('on') is None else bool(body['on'])
    _drive_privacy(_privacy_on)
    return jsonify({'on': _privacy_on})


# A HIDDEN PANEL IS DRIVEN TOO, unlike switch/interrupted: those are acts on a
# panel that is not there, this is how the thing looks when it comes back. And
# evaluate_js never shows a window, so the resize rule above is not in play.
def _drive_privacy(on):
    js = 'true' if on else 'false'
    for w in (_main_window, _clarify_window):
        if w:
            w.evaluate_js('setPrivacy(%s)' % js)
    if _panel_window:
        _panel_window.evaluate_js('npSetPrivacy(%s)' % js)


# THE CLARIFY WINDOW (2026-10-12, Quentin's instruction): clarify as a strip
# down the right edge of the screen, over whatever else is up, so the inbox
# can be worked through beside a browser without the app's window. It is the
# APP at `/clarify` — the same sheet, not a second one — in a third window
# that Ctrl+Alt+O shows and hides. A Project / Calendar / List pick's page is
# the MAIN window's (`_app_pick`); the strip never grows.
_clarify_window = None
_clarify_shown = False
CLARIFY_W = 430
HIDDEN_WINDOWS_AFTER_S = 1.5  # after the main window loads (see __main__)
_hidden_loaded = False  # the Clarify and Google Calendar pages are loading


# THE STRIP IS STICKY (2026-11-17, Quentin's instruction, reversing "it
# floats"): shown, it is a Windows APPBAR on the right edge, so the shell
# takes its strip out of the work area and a maximized or snapped window fits
# beside it, the way they fit beside the taskbar. Registered when the key
# shows it and removed when it goes down; a crash cannot strand it, since
# the shell drops an appbar whose window is gone (measured: within 0.2s of a
# killed process).
_clarify_bar = None  # the APPBARDATA while the strip holds its reservation


class _POINT(ctypes.Structure):
    _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                ('right', ctypes.c_long), ('bottom', ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_ulong), ('rcMonitor', _RECT),
                ('rcWork', _RECT), ('dwFlags', ctypes.c_ulong)]


class _APPBARDATA(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_ulong), ('hWnd', ctypes.c_void_p),
                ('uCallbackMessage', ctypes.c_uint), ('uEdge', ctypes.c_uint),
                ('rc', _RECT), ('lParam', ctypes.c_ssize_t)]


# Placed with SetWindowPos directly, in the physical pixels the work area is
# read in: pywebview's resize()/move() take logical ones and are also a SHOW
# (SWP_SHOWWINDOW, see _panel_show), and this must never show a hidden strip.
def _clarify_place():
    if sys.platform != 'win32':
        left, top, right, bottom = _work_area()
        _clarify_window.resize(CLARIFY_W, bottom - top)
        _clarify_window.move(right - CLARIFY_W, top)
        return
    user32 = ctypes.windll.user32
    hwnd = _own_window('Clarify')
    if not hwnd:
        return
    hwnd = ctypes.c_void_p(hwnd)
    # Docked, it stays on its monitor; shown again, it goes where the cursor is.
    docked = _clarify_bar is not None
    hmon = user32.MonitorFromWindow(hwnd, 2) if docked else _cursor_monitor()
    work = _monitor_rects(hmon)[1]
    if docked:
        rc = _clarify_dock(hwnd, hmon)
        left, top, right, bottom = rc.left, rc.top, rc.right, rc.bottom
    else:
        # Not docked yet: the right edge of the whole work area, where it docks.
        right, top, bottom = work.right, work.top, work.bottom
        left = right - _clarify_strip_w(hmon)
    # NOZORDER | NOACTIVATE
    user32.SetWindowPos(hwnd, None, left, top, right - left, bottom - top, 0x0004 | 0x0010)


# Only once it is SHOWN: Windows pulls a window that is shown wholly outside
# the work area back inside it, and the strip's own reservation is outside it
# (measured: docked first, the strip came up just left of its reserved space).
def _clarify_reserve():
    if sys.platform != 'win32' or _clarify_bar is not None:
        return
    hwnd = _own_window('Clarify')
    if hwnd:
        hwnd = ctypes.c_void_p(hwnd)
        _clarify_dock(hwnd, ctypes.windll.user32.MonitorFromWindow(hwnd, 2))
        _clarify_place()


def _clarify_strip_w(hmon):
    dpi_x, dpi_y = ctypes.c_uint(), ctypes.c_uint()
    ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(hmon), 0,
                                          ctypes.byref(dpi_x), ctypes.byref(dpi_y))
    mon = _monitor_rects(hmon)[0]
    return min(mon.right - mon.left, CLARIFY_W * dpi_x.value // 96)


# ABM_NEW once, then ABM_QUERYPOS (the shell trims the asked-for rectangle off
# the taskbar and any other appbar) and ABM_SETPOS, which is what moves every
# maximized window out of the way. Returns the rectangle the strip now owns.
def _clarify_dock(hwnd, hmon):
    global _clarify_bar
    shell32, user32 = ctypes.windll.shell32, ctypes.windll.user32
    if _clarify_bar is None:
        bar = _APPBARDATA()
        bar.cbSize = ctypes.sizeof(_APPBARDATA)
        bar.hWnd = hwnd.value
        bar.uCallbackMessage = user32.RegisterWindowMessageW('QPA clarify appbar')
        shell32.SHAppBarMessage(0, ctypes.byref(bar))  # ABM_NEW
        _clarify_bar = bar
    bar = _clarify_bar
    w = _clarify_strip_w(hmon)
    mon = _monitor_rects(hmon)[0]
    bar.uEdge = 2  # ABE_RIGHT
    bar.rc.left, bar.rc.top, bar.rc.right, bar.rc.bottom = mon.right - w, mon.top, mon.right, mon.bottom
    shell32.SHAppBarMessage(2, ctypes.byref(bar))  # ABM_QUERYPOS
    bar.rc.left = bar.rc.right - w
    shell32.SHAppBarMessage(3, ctypes.byref(bar))  # ABM_SETPOS
    return bar.rc


def _clarify_undock():
    global _clarify_bar
    if _clarify_bar is not None:
        ctypes.windll.shell32.SHAppBarMessage(1, ctypes.byref(_clarify_bar))  # ABM_REMOVE
    _clarify_bar = None


def _clarify_hide():
    global _clarify_shown
    if not _clarify_shown:
        return
    _clarify_shown = False
    _clarify_window.hide()
    _clarify_undock()
    _clarify_changed()


# What was filed over there changed what the main window shows: its inbox
# count, and every page it has up.
def _clarify_changed():
    if _main_window:
        _main_window.evaluate_js('refreshTodoNow().then(refreshVisible)')


# Showing re-reads the queue (openClarify), so a capture made since the last
# sitting is in it. Hiding goes through closeClarify, which keeps typed notes.
def _clarify_toggle():
    global _clarify_shown
    if not (_clarify_window and _hidden_loaded):
        return False
    if _clarify_shown:
        _clarify_window.evaluate_js('clarifyView.open && closeClarify()')
        _clarify_hide()
    else:
        _clarify_place()
        _clarify_shown = True
        _clarify_window.show()
        _clarify_reserve()
        _clarify_window.evaluate_js('openClarify()')
    return _clarify_shown


@app.route('/api/panel/clarify', methods=['POST'])
def panel_clarify():
    return jsonify({'shown': _clarify_toggle()})


# A PICK'S PAGE IS THE APP WINDOW (2026-11-18, Quentin's instruction,
# replacing the strip filling the screen for one): the strip stays the strip,
# and a Project / Calendar / List pick brings the main window up MAXIMIZED —
# into the work area the docked strip leaves — on the pick's page
# (stripPickStart in app.js). A window, not the strip's own page, so the
# Google Calendar window can come in front of it: the strip is topmost.
# No flow: the strip's pick is over, and the main window puts its page back.
def _app_pick(flow):
    if not _main_window:
        return
    if not flow:
        _main_window.evaluate_js('stripPickStop()')
        return
    _main_window.maximize()
    _main_window.show()
    _main_window.evaluate_js('stripPickStart(%s)' % json.dumps(flow))


# What the strip's SHEET picked, shown on the main window's page (an area
# chip, a project from the search): the pick goes both ways (stripPickShow).
def _app_show(target):
    if _main_window:
        _main_window.evaluate_js('stripPickShow(%s)' % json.dumps(target))


# The other way: what the main window's page says about the strip's pick — a
# pick, one of clarify's keys, or that it was given up there (clarifyFromApp).
# False when the strip has no such pick, so the main window stops making one.
def _clarify_hear(msg):
    if not (_clarify_window and _clarify_shown):
        return False
    return bool(_clarify_window.evaluate_js('clarifyFromApp(%s)' % json.dumps(msg)))


# THE GOOGLE CALENDAR WINDOW (2026-11-17, Quentin's instruction): Google
# Calendar itself, in a fourth window the app loads at launch and keeps
# hidden, so Ctrl+Alt+G (inbox.ahk) brings it up already drawn and, in front,
# puts it away. A window, not a page: Google refuses to be framed
# (X-Frame-Options: SAMEORIGIN). It is the app's webview, which Plucky's night
# block does not stop (his choice), so it is held to Calendar and the pages
# that sign in to it — any other link opens in the default browser, where
# Plucky applies. It stays signed in because the windows keep their storage
# (`_webview_storage`). Closing it hides it; it goes down with the app.
GCAL_URL = 'https://calendar.google.com/calendar/r'
GCAL_TITLE = 'Google Calendar'
GCAL_HOSTS = {'calendar.google.com', 'accounts.google.com', 'accounts.youtube.com',
              'myaccount.google.com', 'gds.google.com',
              'login.microsoftonline.com', 'login.microsoft.com', 'login.live.com'}
GCAL_DOMAINS = ('duosecurity.com', 'princeton.edu')  # any host under them
_gcal_window = None
_gcal_shown = False
_quitting = False


# Whether the calendar window may go to `url` itself. A Workspace sign-in
# lands on www.google.com/a/<domain>/ and /accounts/, which is all of
# www.google.com it may reach.
def _gcal_keeps(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme in ('about', 'data', 'blob'):
        return True
    host = (p.hostname or '').lower()
    if p.scheme != 'https':
        return False
    if host in GCAL_HOSTS or any(host == d or host.endswith('.' + d) for d in GCAL_DOMAINS):
        return True
    return host == 'www.google.com' and p.path.startswith(('/a/', '/accounts/'))


# Signed out — the first launch, or a sign-in that has lapsed — Calendar
# sends the window to its PRODUCT page (measured: workspace.google.com/…/
# products/calendar/), not to a sign-in form. The window goes here instead.
GCAL_SIGNIN = ('https://accounts.google.com/ServiceLogin?service=cl&continue='
               + urllib.parse.quote(GCAL_URL, safe=''))


# WebView2's NavigationStarting, on the UI thread. A link that opens a new
# window already goes to the default browser (pywebview's
# OPEN_EXTERNAL_LINKS_IN_BROWSER); this is the same for one that would
# replace the calendar.
def _gcal_navigating(sender, args):
    url = str(args.Uri)
    if _gcal_keeps(url):
        return
    args.Cancel = True
    p = urllib.parse.urlsplit(url)
    if p.hostname == 'workspace.google.com' and '/products/calendar' in p.path:
        # Off the UI thread: load_url waits on it, and it is inside this event.
        threading.Thread(target=_gcal_window.load_url, args=(GCAL_SIGNIN,), daemon=True).start()
        return
    print('Google Calendar window: sent to the browser:', url)
    webbrowser.open(url)


# before_show: the form and its WebView2 control exist, nothing has loaded.
def _gcal_hook(window):
    if sys.platform == 'win32':
        control = window.native.browser.webview
        control.NavigationStarting += _gcal_navigating
        control.CoreWebView2InitializationCompleted += _gcal_ready
        # KEYS REACH THE PAGE (2026-11-24, Quentin's report: Calendar's
        # shortcuts did nothing after Ctrl+Alt+G). pywebview focuses the page
        # on the FIRST show only, so a window brought back held the focus on
        # its frame until a click. Every activation hands it to the page.
        window.native.Activated += lambda *_: control.Focus()
    else:
        _gcal_quiet.set()  # nothing here to quiet: Calendar may load


# IT NEVER INTERRUPTS (2026-11-18, Quentin's instruction: "remove those weird
# Gcal notifications"). Loaded and hidden all day, Calendar's alert() — its
# "Alerts" reminders — came out of it as bare, untitled message boxes:
# pywebview rewrites every page's alert into WinForms.MessageBox.Show. Here
# alert is nothing, fixed before any script runs so that rewrite is ignored;
# the page is also refused leave to notify, and a notification it sends
# anyway shows nothing. The window opens on pywebview's blank page and
# Calendar is loaded only once this has run (`_gcal_load`), so no page of it
# ever runs without the script.
# 2026-11-21 (reported again): pywebview also leaves Chromium's OWN dialogs on
# (`AreDefaultScriptDialogsEnabled`), so confirm, prompt and "leave this
# page?" could still come out of the hidden window, and a notification
# permission the profile had already saved never asked `_gcal_permission`.
# Here the default dialogs are off and every one is answered unseen, and the
# saved permission is overwritten with Deny at every launch. Measured in a
# hidden WebView2 window: alert returns, confirm false, prompt null,
# Notification.permission 'denied', nothing shown.
GCAL_QUIET_JS = ("Object.defineProperty(window, 'alert', "
                 "{ get: () => function () {}, set: () => {}, configurable: false });")
GCAL_ORIGINS = ('https://calendar.google.com', 'https://www.google.com')
_gcal_quiet = threading.Event()  # set once _gcal_ready has quieted the window


def _gcal_ready(sender, args):
    if not args.IsSuccess:
        return
    from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState
    core = sender.CoreWebView2
    core.Settings.AreDefaultScriptDialogsEnabled = False
    core.ScriptDialogOpening += _gcal_dialog
    core.AddScriptToExecuteOnDocumentCreatedAsync(GCAL_QUIET_JS)
    core.PermissionRequested += _gcal_permission
    core.NotificationReceived += _gcal_notification
    for origin in GCAL_ORIGINS:
        core.Profile.SetPermissionStateAsync(CoreWebView2PermissionKind.Notifications, origin,
                                             CoreWebView2PermissionState.Deny)
    _gcal_quiet.set()


# Calendar itself, once the window is quiet (launch: _load_hidden_windows).
def _gcal_load():
    _gcal_quiet.wait(30)
    _gcal_window.load_url(GCAL_URL)


# A dialog nobody sees: alert, confirm and prompt are dismissed (Cancel),
# and "leave this page?" is let go, so a reload or a sign-in redirect is
# never held up by a question in a hidden window.
def _gcal_dialog(sender, args):
    from Microsoft.Web.WebView2.Core import CoreWebView2ScriptDialogKind
    if args.Kind == CoreWebView2ScriptDialogKind.Beforeunload:
        args.Accept()


def _gcal_permission(sender, args):
    from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState
    if args.PermissionKind == CoreWebView2PermissionKind.Notifications:
        args.State = CoreWebView2PermissionState.Deny


def _gcal_notification(sender, args):
    args.Handled = True


def _gcal_in_front():
    if sys.platform != 'win32':
        return True  # no foreground to read: the key is a plain toggle there
    hwnd = _own_window(GCAL_TITLE)
    return bool(hwnd) and ctypes.windll.user32.GetForegroundWindow() == hwnd


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [('length', ctypes.c_uint), ('flags', ctypes.c_uint),
                ('showCmd', ctypes.c_uint), ('ptMinPosition', _POINT),
                ('ptMaxPosition', _POINT), ('rcNormalPosition', _RECT)]


SW_SHOWNORMAL, SW_SHOWMINIMIZED, SW_SHOWMAXIMIZED = 1, 2, 3
WPF_RESTORETOMAXIMIZED = 2


# Where the app's own calendar is: the main window's frame, maximized if it
# is (or, minimized, would come back maximized). Copied as a PLACEMENT, so
# both rectangles are in one coordinate system on any monitor, and
# SetWindowPlacement shows it already there — never at its old size first.
def _gcal_over_app():
    user32 = ctypes.windll.user32
    main, mine = _own_window(MAIN_TITLE), _own_window(GCAL_TITLE)
    if not main or not mine:
        return False
    wp = _WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(wp)
    if not user32.GetWindowPlacement(ctypes.c_void_p(main), ctypes.byref(wp)):
        return False
    zoomed = wp.showCmd == SW_SHOWMAXIMIZED or (
        wp.showCmd == SW_SHOWMINIMIZED and wp.flags & WPF_RESTORETOMAXIMIZED)
    wp.showCmd = SW_SHOWMAXIMIZED if zoomed else SW_SHOWNORMAL
    wp.flags = 0
    return bool(user32.SetWindowPlacement(ctypes.c_void_p(mine), ctypes.byref(wp)))


# Up over the main window, its size and state, every time it comes up. With
# no main window to copy it comes up where it was left, a minimized one
# restored — only then, because restoring a maximized one un-maximizes it.
def _gcal_bring():
    global _gcal_shown
    _gcal_shown = True
    if sys.platform != 'win32':
        if _main_window:
            _gcal_window.resize(_main_window.width, _main_window.height)
        _gcal_window.show()
        return
    placed = _gcal_over_app()
    _gcal_window.show()
    hwnd = _own_window(GCAL_TITLE)
    if not placed and hwnd and ctypes.windll.user32.IsIconic(ctypes.c_void_p(hwnd)):
        _gcal_window.restore()


def _gcal_put_away():
    global _gcal_shown
    _gcal_shown = False
    _gcal_window.hide()


# The key. In front, it goes away; hidden, minimized or behind something, it
# comes up — and inbox.ahk activates it, since only the process that owns the
# hotkey may take the foreground.
def _gcal_toggle():
    if not (_gcal_window and _hidden_loaded):
        return False
    if _gcal_shown and _gcal_in_front():
        _gcal_put_away()
    else:
        _gcal_bring()
    return _gcal_shown


# The close box (and Alt+F4) put it away instead, so it stays loaded and
# signed in. pywebview runs this synchronously; False cancels the close.
def _gcal_closing():
    if _quitting:
        return True
    _gcal_put_away()
    return False


# Made at launch and kept hidden, so the key shows it already drawn — made
# blank, and Calendar loaded by _gcal_load.
def _gcal_create():
    w = webview.create_window(GCAL_TITLE, None, width=1200, height=860, hidden=True)
    w.events.before_show += _gcal_hook
    w.events.closing += _gcal_closing
    return w


@app.route('/api/panel/gcal', methods=['POST'])
def panel_gcal():
    return jsonify({'shown': _gcal_toggle()})


# Where the windows keep their cookies and storage: on this machine, outside
# the data dir and the repo, because it holds a Google sign-in.
def _webview_storage():
    root = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return os.path.join(root, 'ef-exobrain', 'webview')


@app.route('/api/areas')
def get_areas():
    return jsonify(storage.get_areas())


VALID_PROJECT_TYPES = {'standard', 'review', 'sleep', 'routine'}


@app.route('/api/areas', methods=['POST'])
def post_area():
    data = request.get_json()
    type_ = data.get('type', 'standard')
    if type_ not in VALID_PROJECT_TYPES:
        return jsonify({'error': 'type must be standard, review, sleep, or routine'}), 400
    refusal = storage.area_parent_error(None, data.get('parent_id'))
    if refusal:
        return jsonify({'error': refusal}), 400
    project = storage.create_area(data['name'], type_, data.get('domain_id'), data.get('parent_id'))
    return jsonify(project), 201


@app.route('/api/areas/order', methods=['PUT'])
def put_area_order():
    ids = (request.get_json() or {}).get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({'error': 'ids must be a list of area ids'}), 400
    return jsonify(storage.set_area_order(ids))


@app.route('/api/areas/<int:id>', methods=['PATCH'])
def patch_area(id):
    data = request.get_json()
    if 'type' in data:
        if data['type'] not in VALID_PROJECT_TYPES:
            return jsonify({'error': 'type must be standard, review, sleep, or routine'}), 400
        project = storage.set_project_type(id, data['type'])
    elif 'parent_id' in data:
        refusal = storage.area_parent_error(id, data['parent_id'])
        if refusal:
            return jsonify({'error': refusal}), 400
        project = storage.set_area_parent(id, data['parent_id'])
    elif 'domain_id' in data:
        # Null takes the area out of every domain; an area needs none.
        project = storage.set_area_domain(id, data['domain_id'])
    elif 'qr_node_id' in data:
        project = storage.set_area_qr_node(id, data['qr_node_id'])
    elif 'name' in data:
        name = (data['name'] or '').strip()
        if not name:
            return jsonify({'error': 'An area needs a name.'}), 400
        project = storage.rename_area(id, name)
    else:
        project = storage.set_project_active(id, data['active'])
    return jsonify(project)


@app.route('/api/domains')
def get_domains():
    return jsonify(storage.get_domains())


@app.route('/api/domains', methods=['POST'])
def post_domain():
    data = request.get_json()
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name is required'}), 400
    return jsonify(storage.create_domain(name, (data.get('color') or '').strip() or None)), 201


@app.route('/api/domains/<int:id>', methods=['PATCH'])
def patch_domain(id):
    data = request.get_json() or {}
    name = None
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'name is required'}), 400
    active = data.get('active') if 'active' in data else None
    # A domain's COLOUR is what the plan's spans draw in. Blank clears it, so
    # the key's presence is the decision and `''` is not the same as absent.
    color = storage._UNSET
    if 'color' in data:
        color = (data.get('color') or '').strip()
    if name is None and active is None and color is storage._UNSET:
        return jsonify({'error': 'name, active or color is required'}), 400
    return jsonify(storage.update_domain(id, name, active, color))


@app.route('/api/domains/<int:id>', methods=['DELETE'])
def delete_domain_route(id):
    storage.delete_domain(id)
    return '', 204


# 'waiting' is GTD's Waiting For: handed off, so not startable by you. It drops
# out of the NOW list the same way a future defer date does.
VALID_INBOX_STATUSES = {None, 'active', 'waiting', 'on_hold'}


@app.route('/api/inbox')
def get_inbox():
    return jsonify(storage.get_inbox_items())


@app.route('/api/inbox/active')
def get_inbox_active():
    domain_id = request.args.get('domain_id', type=int)
    storage.seed_recurring_tasks()
    storage.clear_stale_started()
    # No filter = every available item across domains: the Engage context
    # picker narrows client-side so switching contexts costs no round trip.
    # (?area_id was a third branch nothing has called since the pool became
    # domain-scoped, and it had quietly drifted out of lockstep — no inherited
    # deadlines. Removed 2026-08-16: a predicate nobody exercises is a predicate
    # nobody notices going wrong.)
    if domain_id:
        return jsonify(storage.get_active_items_for_domain(domain_id))
    return jsonify(storage.get_active_items_all())


@app.route('/api/recurring')
def get_recurring():
    return jsonify(storage.get_recurring_tasks())


RECURRING_KINDS = ('weekly', 'monthly_nth', 'monthly_date', 'every_n_days')

# 'MM-DD', and nothing else — the deadline rule of a recurring occurrence.
# Checked here rather than trusted, because a malformed one would resolve to no
# deadline at all and look like a feature that quietly does not work.
def _deadline_md(value):
    if value in (None, ''):
        return None, None
    m = re.fullmatch(r'(\d{1,2})-(\d{1,2})', str(value).strip())
    if not m:
        return None, 'deadline_md must be MM-DD'
    month, dom = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 1 <= dom <= 31):
        return None, 'deadline_md must be a real month and day'
    return '%02d-%02d' % (month, dom), None


@app.route('/api/recurring', methods=['POST'])
def post_recurring():
    data = request.get_json()
    if data.get('kind') not in RECURRING_KINDS:
        return jsonify({'error': 'invalid kind'}), 400
    if data.get('spawn') not in (None, 'item', 'project'):
        return jsonify({'error': 'spawn must be item or project'}), 400
    md, err = _deadline_md(data.get('deadline_md'))
    if err:
        return jsonify({'error': err}), 400
    task = storage.create_recurring_task(
        data['name'], data.get('area_id'), data['kind'],
        data.get('days_of_week'), data.get('nth'), data.get('weekday'),
        data.get('interval') or 1, data['anchor_date'], data.get('project_id'),
        spawn=data.get('spawn') or 'item', deadline_md=md, notes=data.get('notes'),
        domain_id=data.get('domain_id')
    )
    return jsonify(task), 201


@app.route('/api/recurring/<int:id>', methods=['PATCH'])
def patch_recurring(id):
    data = request.get_json()
    kwargs = {}
    # The whole editable set, because the clarify sheet a recurring PROJECT is
    # edited in saves its wording, area, notes, deadline rule and schedule at
    # once. storage.RECURRING_FIELDS is the list; this is the validation.
    for key in ('active', 'project_id', 'name', 'area_id', 'domain_id', 'days_of_week', 'nth',
                'weekday', 'interval', 'anchor_date', 'notes'):
        if key in data:
            kwargs[key] = data[key]
    if 'kind' in data:
        if data['kind'] not in RECURRING_KINDS:
            return jsonify({'error': 'invalid kind'}), 400
        kwargs['kind'] = data['kind']
    if 'spawn' in data:
        if data['spawn'] not in ('item', 'project'):
            return jsonify({'error': 'spawn must be item or project'}), 400
        kwargs['spawn'] = data['spawn']
    if 'deadline_md' in data:
        md, err = _deadline_md(data['deadline_md'])
        if err:
            return jsonify({'error': err}), 400
        kwargs['deadline_md'] = md
    if not kwargs:
        return jsonify({'error': 'nothing to update'}), 400
    task = storage.update_recurring_task(id, **kwargs)
    return jsonify(task)


@app.route('/api/recurring/<int:id>', methods=['DELETE'])
def delete_recurring(id):
    storage.delete_recurring_task(id)
    return '', 204


@app.route('/api/inbox', methods=['POST'])
def post_inbox():
    data = request.get_json()
    status = data.get('status')
    if status not in VALID_INBOX_STATUSES:
        return jsonify({'error': 'status must be null, active, waiting, or on_hold'}), 400
    try:
        item = storage.create_inbox_item(data['content'], status,
                                         data.get('area_id'), data.get('project_id'),
                                         data.get('tags'), domain_id=data.get('domain_id'),
                                         list_id=data.get('list_id'),
                                         capture_key=data.get('capture_key'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    _touch_and_sync_inbox()
    # A hotkey capture lands while the main window is open — show it (same
    # pattern as /api/panel/saved). The window's own captures re-render
    # themselves anyway; a second refresh is harmless.
    if _main_window:
        try:
            _main_window.evaluate_js('refreshTodoNow()')
        except Exception:
            pass
    return jsonify(item), 201


@app.route('/api/inbox/<int:id>')
def get_inbox_item_route(id):
    item = storage.get_inbox_item(id)
    if not item:
        return jsonify({'error': 'not found'}), 404
    return jsonify(item)


@app.route('/api/inbox/<int:id>', methods=['DELETE'])
def delete_inbox(id):
    err = _finish_item(id)
    if err:
        return jsonify({'error': err[0]}), err[1]
    _touch_and_sync_inbox()
    return '', 204


# THE ONE DOOR AN ITEM IS FINISHED THROUGH — its delete, and a plan line
# crossed out (day_plan_route). A row the SHEET owns is ticked there first,
# and only deleted here if that succeeded. The order is the whole design:
# delete-then-write would lose the item on a failed write with nothing left
# pointing at the sheet row, and the app would quietly disagree with the
# source of truth forever. A failed write is therefore a VISIBLE refusal —
# the app's own rule that a write with no network fails loudly rather than
# pretending. Returns (error, status) or None.
def _finish_item(id):
    seed = storage.sheets_seed_for_item(id)
    if seed and seed.get('row_number') and seed.get('done_col') is not None:
        sheet_id, tab, creds, _area = _sheets_feed_conf()
        missing = _sheets_missing(sheet_id, tab, creds)
        if missing:
            return missing, 400
        try:
            sheets_set_done(creds, sheet_id, seed['tab'] or tab,
                            seed['row_number'], seed['done_col'],
                            seed['title_col'], seed['title'], True)
        except Exception as exc:
            return f'could not tick the sheet: {exc}', 502
        storage.mark_sheets_written_back(id, True)
    storage.delete_inbox_item(id)
    return None


@app.route('/api/inbox/<int:id>', methods=['PATCH'])
def patch_inbox(id):
    data = request.get_json()
    _s = object()
    content = data.get('content', _s)
    status = data.get('status', _s)
    area_id = data.get('area_id', _s)
    domain_id = data.get('domain_id', _s)
    defer_until = data.get('defer_until', _s)
    project_id = data.get('project_id', _s)
    tags = data.get('tags', _s)
    waiting_on = data.get('waiting_on', _s)
    chase_on = data.get('chase_on', _s)
    notes = data.get('notes', _s)
    pushed = data.get('pushed', _s)
    started_at = data.get('started_at', _s)
    deadline = data.get('deadline', _s)
    after_id = data.get('after_id', _s)
    on_projects = data.get('on_projects', _s)
    if status is not _s and status not in VALID_INBOX_STATUSES:
        return jsonify({'error': 'status must be null, active, waiting, or on_hold'}), 400
    kwargs = {}
    if content is not _s:
        kwargs['content'] = content
    if status is not _s:
        kwargs['status'] = status
    if area_id is not _s:
        kwargs['area_id'] = area_id
    if domain_id is not _s:
        kwargs['domain_id'] = domain_id
    if defer_until is not _s:
        kwargs['defer_until'] = defer_until
    if project_id is not _s:
        kwargs['project_id'] = project_id
    if tags is not _s:
        kwargs['tags'] = tags
    if waiting_on is not _s:
        kwargs['waiting_on'] = waiting_on
    if chase_on is not _s:
        kwargs['chase_on'] = chase_on
    if notes is not _s:
        kwargs['notes'] = notes
    if pushed is not _s:
        kwargs['pushed'] = pushed
    if started_at is not _s:
        kwargs['started_at'] = started_at
    if deadline is not _s:
        kwargs['deadline'] = deadline
    if after_id is not _s:
        kwargs['after_id'] = after_id
    if on_projects is not _s:
        kwargs['on_projects'] = on_projects
    if 'entered_at' in data:
        kwargs['entered_at'] = data['entered_at']
    if 'sent_from' in data:
        kwargs['sent_from'] = data['sent_from']
    if 'list_id' in data:
        kwargs['list_id'] = data['list_id']
    if 'group_id' in data and data['group_id'] is None:
        kwargs['group_id'] = None
    if data.get('kind') in ('item', 'project'):
        kwargs['kind'] = data['kind']
    try:
        item = storage.update_inbox_item(id, **kwargs)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if item is None:
        return jsonify({'error': 'that item is gone — deleted, perhaps on another device'}), 404
    _touch_and_sync_inbox()
    return jsonify(item)


# --- Undo support: capture what a delete would destroy, and replay it ---

@app.route('/api/inbox/<int:id>/snapshot')
def get_inbox_snapshot_route(id):
    snap = storage.get_inbox_snapshot(id)
    if not snap:
        return jsonify({'error': 'not found'}), 404
    return jsonify(snap)


@app.route('/api/inbox/restore', methods=['POST'])
def post_inbox_restore():
    item = storage.restore_inbox_item(request.get_json())
    if not item:
        return jsonify({'error': 'bad snapshot'}), 400
    # Undo owes the INVERSE, and for a sheet-owned row the forward act had two
    # halves: the item went, and the sheet's box was ticked. Putting the item
    # back without unticking would leave the app and the sheet disagreeing,
    # and the next refresh would retract the restored item again — an undo the
    # app undoes by itself sixty seconds later. restore re-inserts the ORIGINAL
    # id, which is why the ledger row still finds it.
    seed = storage.sheets_seed_for_item(item['id'])
    if seed and seed.get('written_back') and seed.get('done_col') is not None:
        sheet_id, tab, creds, _area = _sheets_feed_conf()
        if not _sheets_missing(sheet_id, tab, creds):
            try:
                sheets_set_done(creds, sheet_id, seed['tab'] or tab,
                                seed['row_number'], seed['done_col'],
                                seed['title_col'], seed['title'], False)
                storage.mark_sheets_written_back(item['id'], False)
            except Exception as exc:
                # The item IS back either way; say the half that failed rather
                # than failing the restore the user already saw succeed.
                print('sheet untick failed:', exc)
    _touch_and_sync_inbox()
    return jsonify(item), 201


@app.route('/api/routine-items/restore', methods=['POST'])
def post_routine_item_restore():
    item = storage.restore_routine_item(request.get_json())
    if not item:
        return jsonify({'error': 'bad snapshot'}), 400
    return jsonify(item), 201


@app.route('/api/inbox/<int:id>/push', methods=['POST'])
def push_inbox(id):
    # "not today" — one gesture, no date to choose. Separate from PATCH because
    # it also counts the push for the weekly review.
    item = storage.push_item_to_tomorrow(id)
    _touch_and_sync_inbox()
    return jsonify(item)


@app.route('/api/map')
def get_map():
    return jsonify(storage.get_map_items())


@app.route('/api/inbox/deferred')
def get_deferred_route():
    return jsonify(storage.get_deferred_items())


# --- Engage panel day placements ---

@app.route('/api/engage/placements')
def get_engage_placements_route():
    frm = request.args.get('from')
    if frm:
        return jsonify(storage.get_engage_placements_from(frm))
    date = request.args.get('date') or date_cls.today().isoformat()
    # The day's occasions mint here, on the read that builds the day — the same
    # place seed_recurring_tasks runs from. No scheduler, and walking to a future
    # day mints that day rather than only today.
    storage.mint_occasions(date)
    return jsonify(storage.get_engage_placements(date))


@app.route('/api/calendar/tasks')
def get_calendar_tasks_route():
    frm = request.args.get('from')
    to = request.args.get('to')
    if not frm or not to:
        return jsonify({'error': 'from and to are required'}), 400
    return jsonify(storage.get_placed_tasks(frm, to))


@app.route('/api/engage/placements', methods=['POST'])
def post_engage_placement():
    data = request.get_json()
    date = data.get('date') or date_cls.today().isoformat()
    storage.set_engage_placement(date, data['item_id'], data['minute'], data.get('anchor'))
    return jsonify(storage.get_engage_placements(date)), 201


@app.route('/api/engage/placements/<int:item_id>', methods=['DELETE'])
def delete_engage_placement_route(item_id):
    date = request.args.get('date') or date_cls.today().isoformat()
    storage.delete_engage_placement(date, item_id)
    return '', 204


@app.route('/api/about')
def get_about():
    # Detection lives HERE and not on /api/settings: this is opened by hand,
    # once in a while, and /api/settings is read on every load. A subprocess
    # on the hot path to answer a question nobody asked is how a settings
    # page ends up owning the startup time.
    _detect_app_url()
    return jsonify({'url': _app_url(), 'source': _app_url_source()})


@app.route('/api/blocks/day')
def get_blocks_day_route():
    # The blocks in force on a date, already resolved: overrides applied,
    # cancellations dropped, past-midnight wrapped, yesterday's continuation
    # carried in at a negative start. The client asks rather than re-deciding.
    # ?all=1 keeps the ones you cancelled, which the TIMELINE needs to strike
    # through. Everything else wants the day as it will actually run.
    date = request.args.get('date') or date_cls.today().isoformat()
    return jsonify(storage.block_segments_for(date, with_cancelled=bool(request.args.get('all'))))


# THE CALENDAR READS A RANGE IN ONE REQUEST (2026-10-11, Quentin: tasks and
# gates were slow to appear). The week asked per day — blocks, overrides and
# gates for seven dates, 21 requests plus the tasks — and a browser runs ~6 at
# a time to one host, so the gates and tasks queued behind everything else.
# Each of these is the per-day answer, keyed by date: the same function asked
# once per date, never a second resolution.
def _date_range(frm, to):
    if not (_YMD_RE.match(frm or '') and _YMD_RE.match(to or '')) or frm > to:
        return None
    d, end, out = date_cls.fromisoformat(frm), date_cls.fromisoformat(to), []
    while d <= end and len(out) < 42:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


@app.route('/api/calendar/days')
def get_calendar_days_route():
    dates = _date_range(request.args.get('from'), request.args.get('to'))
    if dates is None:
        return jsonify({'error': 'from and to are YYYY-MM-DD, in order'}), 400
    out = {}
    for d in dates:
        plan = storage.get_day_plan(d)
        out[d] = {'segments': storage.block_segments_for(d, with_cancelled=True),
                  'overrides': storage.get_overrides_for_date(d), 'plan': plan}
        # A planned day's blocks are its plan's. `beneath` is the day the plan
        # replaced, served so it can be read beside the plan while it is being
        # written — the server's answer, never the week re-derived.
        if plan['body'].strip():
            out[d]['beneath'] = storage.block_segments_for(d, plan=False)
    return jsonify(out)


@app.route('/api/engage/day')
def get_engage_day_route():
    # The NOW panel polls this and may well be the first reader of the day.
    storage.mint_occasions(date_cls.today().isoformat())
    return jsonify(storage.get_engage_day())


# --- Occasions: the actions a KIND of event always brings with it ---

@app.route('/api/occasions')
def get_occasions_route():
    return jsonify(storage.get_occasions())


@app.route('/api/occasions', methods=['POST'])
def post_occasion_route():
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    match_text = (data.get('match_text') or '').strip()
    if not name or not match_text:
        return jsonify({'error': 'an occasion needs a name and a word to match'}), 400
    return jsonify(storage.create_occasion(name, match_text)), 201


@app.route('/api/occasions/<int:id>', methods=['PATCH'])
def patch_occasion_route(id):
    data = request.get_json() or {}
    kwargs = {}
    for f in ('name', 'match_text'):
        if f in data:
            v = (data[f] or '').strip()
            if not v:
                return jsonify({'error': f'{f} cannot be empty'}), 400
            kwargs[f] = v
    if 'active' in data:
        kwargs['active'] = data['active']
    occ = storage.update_occasion(id, **kwargs)
    if occ is None:
        return jsonify({'error': 'no such occasion'}), 404
    return jsonify(occ)


@app.route('/api/occasions/<int:id>', methods=['DELETE'])
def delete_occasion_route(id):
    storage.delete_occasion(id)
    return '', 204


@app.route('/api/occasions/<int:id>/items', methods=['POST'])
def post_occasion_item_route(id):
    data = request.get_json() or {}
    content = (data.get('content') or '').strip()
    if not content:
        return jsonify({'error': 'the action needs text'}), 400
    return jsonify(storage.add_occasion_item(
        id, content,
        area_id=data.get('area_id'), project_id=data.get('project_id'),
        tags=data.get('tags') or '', notes=data.get('notes') or '',
        domain_id=data.get('domain_id'))), 201


@app.route('/api/occasions/items/<int:item_id>', methods=['DELETE'])
def delete_occasion_item_route(item_id):
    storage.delete_occasion_item(item_id)
    return '', 204


# --- Routine checklists (their own datatype, attached to routine areas) ---

@app.route('/api/routine-items')
def get_routine_items_route():
    return jsonify(storage.get_routine_items())


@app.route('/api/routine-items', methods=['POST'])
def post_routine_item():
    data = request.get_json()
    content = (data.get('content') or '').strip()
    if not content:
        return jsonify({'error': 'content is required'}), 400
    return jsonify(storage.create_routine_item(data['area_id'], content)), 201


@app.route('/api/routine-items/<int:id>', methods=['PATCH'])
def patch_routine_item(id):
    data = request.get_json()
    item = storage.update_routine_item(id, content=data.get('content'), done=data.get('done'))
    return jsonify(item)


@app.route('/api/routine-items/<int:id>', methods=['DELETE'])
def delete_routine_item_route(id):
    storage.delete_routine_item(id)
    return '', 204


# --- Reference lists (GTD's non-actionable keeps) ---

@app.route('/api/ref')
def get_ref_route():
    return jsonify(storage.get_ref_lists())


@app.route('/api/ref/lists', methods=['POST'])
def post_ref_list():
    data = request.get_json()
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name is required'}), 400
    try:
        return jsonify(storage.create_ref_list(name, data.get('parent_id'),
                                               data.get('kind') or 'list', data.get('body') or '')), 201
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/ref/lists/<int:id>', methods=['PATCH'])
def patch_ref_list(id):
    data = request.get_json()
    name = data.get('name')
    if name is not None:
        name = name.strip()
        if not name:
            return jsonify({'error': 'name is required'}), 400
    try:
        return jsonify(storage.update_ref_list(
            id, name=name, body=data.get('body'),
            parent_id=data['parent_id'] if 'parent_id' in data else storage._UNSET))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/ref/lists/<int:id>/append', methods=['POST'])
def post_ref_doc_append(id):
    text = ((request.get_json() or {}).get('text') or '').strip()
    if not text:
        return jsonify({'error': 'text is required'}), 400
    try:
        return jsonify(storage.append_ref_doc(id, text))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/ref/lists/<int:id>', methods=['DELETE'])
def delete_ref_list_route(id):
    storage.delete_ref_list(id)
    # A list's to-dos went with it.
    _touch_and_sync_inbox()
    return '', 204


# A list's items are to-dos since 2026-11-19: they are written through
# /api/inbox (list_id), and /api/ref/items is gone.


# --- Social exposure v1 (grid, calibration, spec + dose lines; dryrun) ---

# ── Self-monitoring: metrics (2026-08-16) ────────────────────
#
# Definitions are config; entries are the day's answers. Nothing here judges
# anything: a metric is DISPLAY ONLY (Quentin) — no value drives money. What
# CAN gate is the routine step that asks them, through the ordinary hard/soft
# rule, so a gate demands that you ANSWERED, never a particular answer.

@app.route('/api/metrics')
def get_metrics_route():
    return jsonify(storage.get_metrics())


@app.route('/api/metrics', methods=['POST'])
def post_metric():
    data = request.get_json() or {}
    if not (data.get('name') or '').strip():
        return jsonify({'error': 'name is required'}), 400
    return jsonify(storage.create_metric(data)), 201


@app.route('/api/metrics/<int:id>', methods=['PATCH'])
def patch_metric(id):
    data = request.get_json() or {}
    if 'name' in data and not (data.get('name') or '').strip():
        return jsonify({'error': 'name cannot be blank'}), 400
    return jsonify(storage.update_metric(id, data))


@app.route('/api/metrics/<int:id>', methods=['DELETE'])
def delete_metric_route(id):
    storage.delete_metric(id)
    return '', 204


# What one step asks on one date, with whatever has been answered already.
@app.route('/api/metrics/step/<int:step_id>')
def get_metrics_for_step(step_id):
    ymd = request.args.get('date') or date_cls.today().isoformat()
    return jsonify({
        'date': ymd,
        'metrics': storage.metrics_for_step(step_id, ymd),
        'complete': storage.metrics_step_complete(step_id, ymd),
    })


@app.route('/api/metrics/entry', methods=['PUT'])
def put_metric_entry():
    data = request.get_json() or {}
    if data.get('metric_id') is None or data.get('step_id') is None:
        return jsonify({'error': 'metric_id and step_id are required'}), 400
    ymd = data.get('date') or date_cls.today().isoformat()
    entry = storage.set_metric_entry(ymd, int(data['metric_id']), int(data['step_id']),
                                     data.get('value'))
    return jsonify({'entry': entry,
                    'complete': storage.metrics_step_complete(int(data['step_id']), ymd)})


# What the Metrics page reads: every metric with its recent answers. The window
# is a READ, so defaulting it to "the last 60 days ending today" is the honest
# answer to a question that named no dates.
@app.route('/api/metrics/overview')
def get_metrics_overview():
    end = request.args.get('end') or date_cls.today().isoformat()
    days = max(1, min(int(request.args.get('days') or 60), 400))
    start = (date_cls.fromisoformat(end) - timedelta(days=days - 1)).isoformat()
    return jsonify({'start': start, 'end': end,
                    'metrics': storage.metrics_overview(start, end)})


@app.route('/api/metrics/<int:id>/history')
def get_metric_history(id):
    end = request.args.get('end') or date_cls.today().isoformat()
    start = request.args.get('start') or (
        date_cls.fromisoformat(end) - timedelta(days=59)).isoformat()
    return jsonify(storage.metric_history(id, start, end))


# The social surface is off (storage.SOCIAL_ENABLED). Every WRITE below is
# refused at the door -- a hidden surface is not a lock, and a stale tab or a
# replayed undo would otherwise still file a plan nothing renders. The READS are
# left working on purpose: they answer questions about rows that still exist,
# and a 404 there would only turn a hidden surface into a broken one.
def _social_off():
    if not storage.SOCIAL_ENABLED:
        return jsonify({'error': 'the social surface is disabled '
                                 '(storage.SOCIAL_ENABLED)'}), 409
    return None


@app.route('/api/social')
def get_social_route():
    levels = storage.get_social_levels()
    anchor = storage.get_social_anchor()
    return jsonify({'levels': levels, 'anchor': anchor, 'd': storage.get_social_d(),
                    'axes': storage.SOCIAL_FAMILY_AXES})


@app.route('/api/social/levels/<int:id>', methods=['PATCH'])
def patch_social_level(id):
    off = _social_off()
    if off:
        return off
    data = request.get_json()
    rating = data.get('rating')
    if rating is not None:
        rating = max(0, min(10, int(rating)))
    return jsonify(storage.set_social_level_rating(id, rating))


@app.route('/api/social/anchor', methods=['PUT'])
def put_social_anchor():
    off = _social_off()
    if off:
        return off
    data = request.get_json()
    anchor = {k: data.get(k) for k in ('warmth', 'medium', 'ask')}
    if not all(anchor.values()):
        return jsonify({'error': 'anchor needs warmth, medium and ask level ids'}), 400
    storage.set_setting('social_anchor', json.dumps(anchor))
    return jsonify({'anchor': anchor, 'd': storage.get_social_d()})


@app.route('/api/social/day')
def get_social_day_route():
    date = request.args.get('date') or date_cls.today().isoformat()
    return jsonify(storage.get_social_day(date))


@app.route('/api/social/specs', methods=['POST'])
def post_social_spec():
    off = _social_off()
    if off:
        return off
    data = request.get_json()
    date = data.get('date') or date_cls.today().isoformat()
    # id+price present only when an undo replays a removed spec verbatim.
    spec = storage.add_social_spec(date, data.get('family', 'directed'),
                                   data.get('levels') or {},
                                   data.get('person'), data.get('opener'),
                                   id=data.get('id'), price=data.get('price'))
    if spec is None:
        return jsonify({'error': 'unpriceable — calibrate the chosen levels first'}), 400
    storage.sync_social_spec_items(date)
    return jsonify(spec), 201


@app.route('/api/social/specs/<int:id>', methods=['DELETE'])
def delete_social_spec_route(id):
    off = _social_off()
    if off:
        return off
    date = storage.delete_social_spec(id)
    if date:
        storage.sync_social_spec_items(date)
    return '', 204


@app.route('/api/social/reps', methods=['POST'])
def post_social_rep():
    off = _social_off()
    if off:
        return off
    data = request.get_json()
    data['date'] = data.get('date') or date_cls.today().isoformat()
    rep = storage.add_social_rep(data)
    if rep is None:
        return jsonify({'error': 'unpriceable — calibrate the chosen levels first'}), 400
    return jsonify(rep), 201


@app.route('/api/social/reps/<int:id>', methods=['DELETE'])
def delete_social_rep_route(id):
    off = _social_off()
    if off:
        return off
    storage.delete_social_rep(id)
    return '', 204


# --- GTD projects (Horizon 1), stored as inbox_item rows with kind='project' ---

@app.route('/api/projects')
def list_projects():
    area_id = request.args.get('area_id', type=int)
    if area_id:
        return jsonify(storage.get_area_projects(area_id))
    return jsonify(storage.get_all_projects())


@app.route('/api/projects', methods=['POST'])
def post_project():
    data = request.get_json()
    content = (data.get('content') or '').strip()
    if not content:
        return jsonify({'error': 'content is required'}), 400
    return jsonify(storage.create_project(content, data.get('area_id'),
                                          data.get('domain_id'))), 201


@app.route('/api/projects/<int:id>', methods=['PATCH'])
def patch_project(id):
    data = request.get_json()
    content = (data.get('content') or '').strip()
    if not content:
        return jsonify({'error': 'content is required'}), 400
    return jsonify(storage.update_inbox_item(id, content=content))


@app.route('/api/projects/<int:id>', methods=['DELETE'])
def delete_project_route(id):
    storage.delete_project(id)
    return '', 204


@app.route('/api/areas/<int:id>', methods=['DELETE'])
def delete_area(id):
    storage.delete_area(id)
    return '', 204


@app.route('/api/blocks')
def get_blocks():
    return jsonify(storage.get_blocks())


@app.route('/api/blocks', methods=['POST'])
def post_block():
    data = request.get_json()
    refused = _refuse_dated_weekly(data)
    if refused:
        return refused
    days = data['days']
    for day in days:
        overlap = storage.validate_no_overlap(day, data['start_time'], data['end_time'])
        if overlap:
            return jsonify({'error': f'Overlaps with {overlap}'}), 409
    blocks = []
    for day in days:
        block = storage.create_block(
            data['label'], data['color'], day,
            data['start_time'], data['end_time'], data.get('area_id'),
            data.get('location_id'), data.get('domain_id'),
            data.get('description') or '', data.get('priority')
        )
        blocks.append(block)
    return jsonify(blocks), 201


@app.route('/api/blocks/<int:id>', methods=['DELETE'])
def delete_block(id):
    # ?effective_from= dates the removal instead of doing it: the block keeps
    # running, and leaves the timeline on that day.
    effective_from = request.args.get('effective_from') or None
    if effective_from:
        if not _YMD_RE.match(effective_from):
            return jsonify({'error': 'effective_from must be YYYY-MM-DD'}), 400
        return jsonify(storage.schedule_block_change(
            id, {storage.BLOCK_DELETE_FIELD: 1}, effective_from))
    storage.delete_block(id)
    return '', 204


# Calling one off. The forward change was never applied, so there is nothing to
# undo — the row is simply as it always was.
@app.route('/api/blocks/<int:id>/scheduled/<field>', methods=['DELETE'])
def cancel_block_scheduled(id, field):
    storage.cancel_block_change(id, field)
    return jsonify(storage.block_scheduled_changes(id))


@app.route('/api/blocks/<int:id>', methods=['PATCH'])
def patch_block(id):
    data = request.get_json()
    refused = _refuse_dated_weekly(data)
    if refused:
        return refused
    # A DATE turns the same patch into a scheduled one: nothing about the block
    # changes today, and every surface that draws a day resolves it through
    # storage.row_as_of from that date on. No 24h rule here — a block is not on
    # the money path, so the only floor is the date itself.
    effective_from = data.pop('effective_from', None) or None
    if effective_from:
        if not _YMD_RE.match(effective_from):
            return jsonify({'error': 'effective_from must be YYYY-MM-DD'}), 400
        # The overlap check is deliberately NOT run: it asks about the week as
        # it is now, and a block moving on Wednesday may legitimately overlap a
        # block that is itself moving that day. The clash, if there is one,
        # shows on the day it happens.
        return jsonify(storage.schedule_block_change(id, data, effective_from))
    # Pausing is the one patch that does not move the block, so it does not go
    # through the overlap check — a paused block occupies no time at all.
    if set(data) == {'active'}:
        return jsonify(storage.set_block_active(id, data['active']))
    overlap = storage.validate_no_overlap(
        data['day_of_week'], data['start_time'], data['end_time'], exclude_id=id
    )
    if overlap:
        return jsonify({'error': f'Overlaps with {overlap}'}), 409
    block = storage.update_block(
        id, data['label'], data['color'], data['day_of_week'],
        data['start_time'], data['end_time'], data.get('area_id'),
        data.get('location_id'), data.get('domain_id'),
        {k: data[k] for k in ('description', 'priority') if k in data}
    )
    return jsonify(block)


@app.route('/api/overrides')
def get_overrides():
    date = request.args.get('date', '')
    return jsonify(storage.get_overrides_for_date(date))


@app.route('/api/overrides', methods=['POST'])
def post_override():
    data = request.get_json()
    fields = {}
    if 'cancelled' in data:
        fields['cancelled'] = 1 if data['cancelled'] else 0
    if 'start_time' in data:
        fields['start_time'] = data['start_time']
    if 'end_time' in data:
        fields['end_time'] = data['end_time']
    override = storage.upsert_override(data['block_id'], data['date'], **fields)
    return jsonify(override), 201


@app.route('/api/overrides/<int:id>', methods=['DELETE'])
def delete_override(id):
    storage.delete_override(id)
    return '', 204


# THE WEEK AND THE DAY ARE TWO STORES, AND A WRITE NAMES ONE (2026-10-03,
# Quentin's instruction: "do NOT mix the two"). GLOBAL: /api/blocks — weekdays,
# and a change dated forward with effective_from. LOCAL: /api/overrides (a
# weekly block's one date) and /api/day-blocks (a block that exists on one
# date only). A field belonging to the other half is REFUSED, never ignored:
# a `date` dropped silently off a weekly write is a one-off turned into every
# Tuesday, which is exactly the mix this exists to stop.
WEEKLY_ONLY = ('days', 'day_of_week', 'effective_from', 'active', 'priority')


def _refuse_dated_weekly(data):
    if 'date' in (data or {}):
        return jsonify({'error': 'the weekly schedule has no dates — a block for one '
                                 'date is POST /api/day-blocks, a weekly block\'s one '
                                 'date is POST /api/overrides'}), 400
    return None


def _day_block_body(data, partial):
    out = {}
    if 'date' in data or not partial:
        if not _YMD_RE.match(str(data.get('date') or '')):
            return None, 'date must be YYYY-MM-DD'
        out['date'] = data['date']
    if 'start_min' in data or 'end_min' in data or not partial:
        span, err = _plan_span_bounds(data)
        if err:
            return None, 'start_min and end_min are minutes from that date\'s midnight, ' \
                         'at least 5 apart, ending by 2880'
        out['start_min'], out['end_min'] = span
    if 'label' in data or not partial:
        label = str(data.get('label') or '').strip()
        if not label:
            return None, 'a block needs a label'
        out['label'] = label
    if 'color' in data or not partial:
        if not re.match(r'^#[0-9a-fA-F]{6}$', str(data.get('color') or '')):
            return None, 'color must be #rrggbb'
        out['color'] = data['color']
    for k in ('area_id', 'domain_id', 'location_id'):
        if k in data:
            out[k] = data[k] or None
    if 'description' in data:
        out['description'] = str(data.get('description') or '')
    return out, None


@app.route('/api/day-blocks')
def get_day_blocks_route():
    start = request.args.get('from') or ''
    end = request.args.get('to') or start
    if not (_YMD_RE.match(start) and _YMD_RE.match(end)):
        return jsonify({'error': 'from and to must be YYYY-MM-DD'}), 400
    return jsonify(storage.get_day_blocks(start, end))


@app.route('/api/day-blocks', methods=['POST'])
def post_day_block():
    data = request.get_json(force=True) or {}
    weekly = [k for k in WEEKLY_ONLY if k in data]
    if weekly:
        return jsonify({'error': f'{", ".join(weekly)} belong to the weekly schedule '
                                 '(/api/blocks); a day block is one date'}), 400
    body, err = _day_block_body(data, partial=False)
    if err:
        return jsonify({'error': err}), 400
    # `id` is only ever sent by an undo replaying a delete.
    return jsonify(storage.create_day_block(
        body['date'], body['start_min'], body['end_min'], body['label'], body['color'],
        body.get('area_id'), body.get('domain_id'), body.get('location_id'),
        body.get('description') or '', id=data.get('id') or None)), 201


@app.route('/api/day-blocks/<int:id>', methods=['GET', 'PATCH', 'DELETE'])
def day_block_route(id):
    row = storage.get_day_block(id)
    if not row:
        return jsonify({'error': 'no such day block'}), 404
    if request.method == 'GET':
        return jsonify(row)
    if request.method == 'DELETE':
        # A grouping's block taken off the day goes back to the staging, its
        # to-dos with it — never deleted out from under the grouping.
        if row.get('group_id'):
            storage.float_group(row['group_id'])
        else:
            storage.delete_day_block(id)
        return '', 204
    data = request.get_json(force=True) or {}
    weekly = [k for k in WEEKLY_ONLY if k in data]
    if weekly:
        return jsonify({'error': f'{", ".join(weekly)} belong to the weekly schedule '
                                 '(/api/blocks); a day block is one date'}), 400
    if ('start_min' in data) != ('end_min' in data):
        return jsonify({'error': 'send start_min and end_min together'}), 400
    body, err = _day_block_body(data, partial=True)
    if err:
        return jsonify({'error': err}), 400
    return jsonify(storage.update_day_block(id, body))


# GROUPINGS (2026-11-28, Quentin's design "Calendar Staging"): blocks staged
# beside the calendar (storage.block_group). Floating, a grouping is on no
# day; /place puts it on the date the client sends (never defaulted) as a day
# block, and /float takes it off whatever date its block holds.
def _group_body(data):
    out = {}
    if 'label' in data:
        label = (data.get('label') or '').strip()
        if not label:
            return None, 'A grouping needs a name.'
        out['label'] = label
    # A rename from the panel: the words after the category, which stays.
    if isinstance(data.get('title'), str):
        out['title'] = data['title'].strip()
    if 'dur_min' in data:
        try:
            dur = int(data['dur_min'])
        except (TypeError, ValueError):
            return None, 'dur_min must be minutes'
        if not 15 <= dur <= 16 * 60:
            return None, 'A grouping is 15 minutes to 16 hours.'
        out['dur_min'] = dur
    return out, None


@app.route('/api/groups', methods=['GET', 'POST'])
def groups_route():
    if request.method == 'GET':
        return jsonify(storage.get_groups())
    data = request.get_json(force=True) or {}
    body, err = _group_body(dict({'label': 'New grouping', 'dur_min': 60}, **data))
    if err:
        return jsonify({'error': err}), 400
    # `id` and `tasks` are only ever sent by an undo replaying a delete.
    return jsonify(storage.create_group(body['label'], body['dur_min'], id=data.get('id') or None,
                                        tasks=[int(t) for t in data.get('tasks') or []],
                                        gate=data.get('gate') if data.get('gate') in (1, 2) else 0)), 201


@app.route('/api/groups/<int:id>', methods=['PATCH', 'DELETE'])
def group_route(id):
    g = storage.get_group(id)
    if not g:
        return jsonify({'error': 'no such grouping'}), 404
    if request.method == 'DELETE':
        if g['placed']:
            return jsonify({'error': 'Take it off the calendar first.'}), 409
        storage.delete_group(id)
        return '', 204
    body, err = _group_body(request.get_json(force=True) or {})
    if err:
        return jsonify({'error': err}), 400
    return jsonify(storage.update_group(id, body))


@app.route('/api/groups/<int:id>/tasks', methods=['POST'])
def group_task_add(id):
    data = request.get_json(force=True) or {}
    if not storage.get_group(id) or not data.get('item_id'):
        return jsonify({'error': 'a grouping and an item_id'}), 400
    return jsonify(storage.group_add_task(id, int(data['item_id']), data.get('position')))


@app.route('/api/groups/<int:id>/tasks/<int:item_id>', methods=['DELETE'])
def group_task_remove(id, item_id):
    return jsonify(storage.group_remove_task(id, item_id))


@app.route('/api/groups/<int:id>/place', methods=['POST'])
def group_place(id):
    data = request.get_json(force=True) or {}
    ymd = data.get('date') or ''
    if not _YMD_RE.match(ymd) or not isinstance(data.get('start_min'), int):
        return jsonify({'error': 'date (YYYY-MM-DD) and start_min are required'}), 400
    base = storage.get_day_plan(ymd)['body']
    text, line, err = storage.group_plan_text(id, ymd, data['start_min'])
    if err:
        return jsonify({'error': err}), 409
    # A gate put back where its ledger row already stands (the undo of moving
    # it to groupings) is restored, not added: the lock lets that one through.
    g = storage.get_group(id)
    key = (data['start_min'], data['start_min'] + g['dur_min'])
    free = {key} if g.get('gate') and any((r['start_min'], r['end_min']) == key
                                          for r in storage.plan_gates_on(ymd)) else ()
    plan = _write_day_plan(ymd, text, base, free=free)
    if plan.get('refused'):
        return jsonify({'error': plan['refused']}), 409
    storage.delete_group(id)
    return jsonify({'date': ymd, 'line': line, 'start_min': data['start_min'], 'label': g['label']})


# A PLAN BLOCK TAKEN OFF ITS DAY becomes a grouping: by `line`, or by `start`
# and `label` (what an undo of a placing knows). The date is the block's own.
@app.route('/api/plan-blocks/float', methods=['POST'])
def plan_block_float():
    data = request.get_json(force=True) or {}
    ymd = data.get('date') or ''
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date (YYYY-MM-DD) is required'}), 400
    base = storage.get_day_plan(ymd)['body']
    text, fields, err = storage.plan_block_group(ymd, line=data.get('line'), start=data.get('start'),
                                                 label=data.get('label'))
    if err:
        return jsonify({'error': err}), 409
    # ANY BLOCK, PAST ONES TOO (2026-12-04, Quentin's instruction): a gate
    # whose window has opened comes out whole; its ledger row stays judged.
    free = {(fields['start'], fields['end'])} if fields['gate'] else ()
    plan = _write_day_plan(ymd, text, base, free=free)
    if plan.get('refused'):
        return jsonify({'error': plan['refused']}), 409
    g = storage.create_group(fields['label'], fields['dur_min'], tasks=fields['tasks'], gate=fields['gate'])
    return jsonify(dict(g, from_start=fields['start'], from_date=ymd))


# A plan block dropped on a block of its category nests under it. Answers
# the plan as it was (`before`) and is (`after`): the undo puts `before` back
# through the PUT, `after` as its base.
@app.route('/api/plan-blocks/nest', methods=['POST'])
def plan_block_nest():
    data = request.get_json(force=True) or {}
    ymd = data.get('date') or ''
    if not _YMD_RE.match(ymd) or not isinstance(data.get('line'), int) or not isinstance(data.get('start'), int):
        return jsonify({'error': 'date (YYYY-MM-DD), line and start are required'}), 400
    base = storage.get_day_plan(ymd)['body']
    text, line, err = storage.plan_block_nest(ymd, data['line'], data['start'])
    if err:
        return jsonify({'error': err}), 409
    plan = _write_day_plan(ymd, text, base)
    if plan.get('refused'):
        return jsonify({'error': plan['refused']}), 409
    return jsonify({'line': line, 'before': base, 'after': plan['body']})


@app.route('/api/groups/<int:id>/float', methods=['POST'])
def group_float(id):
    if not storage.get_group(id):
        return jsonify({'error': 'no such grouping'}), 404
    return jsonify(storage.float_group(id))


# A DAY'S PLAN (2026-10-28): the text, by date. LOCAL like a day block — the
# date is in the path and never defaulted. Its blocks are read back through
# /api/calendar/days and every other day read, resolved from this text.
@app.route('/api/day-plan/<ymd>', methods=['GET', 'PUT'])
def day_plan_route(ymd):
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    if request.method == 'GET':
        p = storage.get_day_plan(ymd)
        if not p['body'].strip():
            p['suggestion'] = storage.plan_suggestion(ymd)
        return jsonify(p)
    data = request.get_json(force=True) or {}
    # `replaces` alone switches whether the plan replaces the day's blocks
    # and events (off: it takes only the hours it names).
    if 'body' not in data and isinstance(data.get('replaces'), bool):
        if not storage.set_day_plan_replaces(ymd, data['replaces']):
            return jsonify({'error': 'that day has no plan'}), 409
        return jsonify(storage.get_day_plan(ymd))
    if not isinstance(data.get('body'), str):
        return jsonify({'error': 'send the plan as body (text; blank clears it)'}), 400
    # `base`: the text the writer's field started from, so the tasks it never
    # saw (written in by the server meanwhile) are not read as removed.
    base = data.get('base') if isinstance(data.get('base'), str) else None
    plan = _write_day_plan(ymd, data['body'], base, nest=data.get('nest') is True)
    if plan.get('refused'):
        return jsonify({'error': plan['refused']}), 409
    return jsonify(plan)


# THE PLAN'S ONE DOOR, for the PUT above and for a grouping written in or
# taken out (2026-11-28). A `!` line is a PHOTO GATE: locked once its window
# opens, and committed by the same look that saves it (qr_judge, PHOTO
# GATES). The lock is asked of the text the save would store — the writer's,
# with what changed through the items merged in — so a task finished
# elsewhere under an open gate is not read as this save changing the gate.
# A crossed-out task is finished through the one door; one that could not be
# (a sheet that refused its tick) stays, and the next save asks again.
def _write_day_plan(ymd, body, base, nest=False, free=()):
    plan = storage.set_day_plan(ymd, body, base, nest=nest,
                                guard=lambda old, new: qr_judge.plan_lock_refusal(ymd, new, old=old,
                                                                                  free=free))
    if plan.get('refused'):
        return plan
    failed = [i for i in plan.pop('complete') if _finish_item(i)]
    if failed:
        plan['unfinished'] = failed
    _touch_and_sync_inbox()
    qr_judge.plan_commit(ymd)
    return plan


# PHOTO GATES (2026-10-30, Quentin's instruction): a `!` line in a day's plan,
# cleared by photos Claude Code judges on the desktop (photo_judge.py). Every
# answer about one is qr_judge's; these routes only carry it. Photos are files
# in the data dir's gate-photos/, never the db. Nothing here is undoable: a
# proof is a statement to the judge, like a scan.
@app.route('/api/plan-gates')
def get_plan_gates():
    ymd = request.args.get('date') or date_cls.today().isoformat()
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    return jsonify(qr_judge.plan_gates_view(ymd))


# THE PROOF IS HIS: an assistant may read a gate and may not send, judge or
# silence one — a verdict from the session he can ask for one is no verdict.
@app.route('/api/plan-gates/<int:id>/proof', methods=['POST'])
def post_plan_gate_proof(id):
    if _is_assistant_write():
        return jsonify({'error': 'Only he sends proof for a gate'}), 403
    data = request.get_json() or {}
    kind, refusal = qr_judge.photo_proof_kind(storage.plan_gate_get(id))
    if refusal:
        return jsonify({'error': refusal}), 409
    shots = [re.match(r'^data:([\w/+.-]+);base64,(.*)$', d or '', re.S)
             for d in data.get('photos') or []]
    if not all(m and m.group(1) in storage.GATE_PHOTO_TYPES for m in shots):
        return jsonify({'error': 'Photos must be JPEG, PNG, WebP, GIF or HEIC images'}), 400
    comment = str(data.get('comment') or '').strip()[:2000]
    if not shots and (kind == 'proof' or not comment):
        return jsonify({'error': 'Paste a photo' + (' or say why' if kind == 'appeal' else '')}), 400
    photos = [storage.save_photo(storage.GATE_PHOTO_DIR, base64.b64decode(m.group(2)), m.group(1),
                                 types=storage.GATE_PHOTO_TYPES)
              for m in shots]
    return jsonify({'id': storage.plan_gate_add_proof(id, kind, photos, comment), 'kind': kind})


# The desktop judge's heartbeat: it says whether Claude Code is there, and is
# handed what to judge and which failures to announce.
@app.route('/api/plan-gates/judge', methods=['POST'])
def post_photo_judge_poll():
    if _is_assistant_write():
        return jsonify({'error': 'The photo judge is not an assistant tool'}), 403
    return jsonify(qr_judge.photo_judge_poll(bool((request.get_json() or {}).get('claude'))))


@app.route('/api/plan-gates/proofs/<int:id>/verdict', methods=['POST'])
def post_photo_verdict(id):
    if _is_assistant_write():
        return jsonify({'error': 'The photo judge is not an assistant tool'}), 403
    data = request.get_json() or {}
    if not isinstance(data.get('pass'), bool):
        return jsonify({'error': 'send pass (true or false) and a reason'}), 400
    refusal = qr_judge.photo_verdict_refusal(storage.plan_gate_proof_get(id), verdict=data)
    if refusal or not storage.plan_gate_verdict(id, 'pass' if data['pass'] else 'fail',
                                                str(data.get('reason') or '')[:2000]):
        return jsonify({'error': refusal or 'This proof was already judged'}), 409
    return jsonify({'ok': True})


@app.route('/api/plan-gates/<int:id>/notified', methods=['POST'])
def post_plan_gate_notified(id):
    if _is_assistant_write():
        return jsonify({'error': 'The photo judge is not an assistant tool'}), 403
    data = request.get_json() or {}
    if data.get('notice'):
        storage.plan_gate_noticed(id, str(data['notice']))
    else:
        storage.plan_gate_notified(id, str(data.get('key') or ''))
    return jsonify({'ok': True})


# The phone's half of a photo gate's notices (qr_judge.plan_gate_notices): the
# server is always up, where the desktop that judges may be closed. Run by the
# process that owns the db, from __main__. Marked only once SENT, so a failed
# send is tried again while its window is still open.
PLAN_NOTICE_S = 30


def _send_plan_notices():
    for n in qr_judge.plan_gate_notices('phone'):
        if _push(n['title'], n['body']):
            storage.plan_gate_noticed(n['id'], n['token'])


def _plan_notice_loop():
    while True:
        try:
            _send_plan_notices()
        except Exception as e:
            print(f'plan gate notice failed: {e}')
        time.sleep(PLAN_NOTICE_S)


@app.route('/gate-photos/<name>')
def gate_photo_file(name):
    if not storage.VISION_NAME.match(name):
        return jsonify({'error': 'No such photo'}), 404
    return send_from_directory(os.path.abspath(storage.GATE_PHOTO_DIR), name)


# Local snapshot only. Git is no longer a sync or backup layer for data: the
# repo carries code, the data dir carries data, and durability is the restic
# timer's job (encrypted client-side, offsite, versioned — deploy/BACKUPS.md).
# Nothing here commits or pushes, which is also what lets the server run from
# a read-only public clone with no deploy key.
def _daily_backup():
    # The daybook runs FIRST and on every start, not once a day: it is cheap
    # (it rewrites only what changed) and today's file should be current even
    # when the snapshot has already been taken. A failure here must not cost
    # the snapshot — the database backup is the one that has to happen.
    try:
        written = daybook.catch_up()
        if written:
            print(f'daybook: {len(written)} day file(s) written '
                  f'({written[0]} … {written[-1]})')
    except Exception as e:
        print(f'daybook: failed, snapshot continues — {e}')
    if storage.get_settings().get('last_backup_date') == date_cls.today().isoformat():
        return
    storage.backup_db()


if not os.environ.get('PT_SERVER'):
    threading.Thread(target=_daily_backup, daemon=True).start()


@app.route('/api/settings', methods=['GET'])
def get_settings():
    # qr_worker_url lives in config.json, not the setting table, but the client
    # needs it to build scan URLs. Serving it here keeps ONE source of truth —
    # it used to be hardcoded separately in app.js, so changing the Worker
    # meant changing two files and finding out later if you missed one.
    # social_enabled is a CODE flag, not a setting row: it is served here for
    # the same reason gate_scan_url is -- the client needs the answer and there
    # must be one source of it. Nothing writes it; PATCH /api/settings would
    # only store a dead row of the same name.
    return jsonify(dict(storage.get_settings(), gate_scan_url=_gate_scan_url(),
                        app_url=_app_url(),
                        social_enabled=storage.SOCIAL_ENABLED))


VALID_TIMEZONES = [
    'America/Los_Angeles', 'America/Denver', 'America/Chicago', 'America/New_York',
    'America/Sao_Paulo', 'UTC', 'Europe/London', 'Europe/Paris', 'Europe/Berlin',
    'Europe/Athens', 'Africa/Cairo', 'Asia/Dubai', 'Asia/Kolkata', 'Asia/Bangkok',
    'Asia/Shanghai', 'Asia/Tokyo', 'Australia/Sydney', 'Pacific/Auckland',
]


@app.route('/api/settings', methods=['PATCH'])
def patch_settings():
    data = request.get_json()
    if 'timezone' in data and data['timezone'] not in VALID_TIMEZONES:
        return jsonify({'error': 'unknown timezone'}), 400
    if 'gate_streak_since' in data:
        # Where the miss streak starts counting: moving it forward would reset
        # the streak, and lower every stake, without waiting. Written once.
        return jsonify({'error': 'gate_streak_since is written once by the server'}), 400
    for key, value in data.items():
        storage.set_setting(key, value)
    if 'timezone' in data:
        # Shift the whole server, then re-expand the calendar: stored gcal
        # times are naive local, so they must be re-parsed in the new zone.
        # The judge and the scan server pick the new zone up on their next
        # run — each applies the lever itself at startup.
        storage.apply_timezone()
        threading.Thread(target=_refresh_all_calendars, daemon=True).start()
    # Same shape as GET — a client that assigns this response over its settings
    # state would otherwise lose qr_worker_url until the next full load.
    return jsonify(dict(storage.get_settings(), gate_scan_url=_gate_scan_url(),
                        app_url=_app_url()))


# THE VISION HORIZON'S PHOTOS (2026-10-07): a photo arrives as a data URL,
# so the one JSON door (apiSend) carries it; `name` is an undo putting one
# back where it was.
@app.route('/api/vision', methods=['GET'])
def get_vision():
    return jsonify(storage.vision_photos())


@app.route('/api/vision', methods=['POST'])
def post_vision():
    data = request.get_json() or {}
    m = re.match(r'^data:([\w/+.-]+);base64,(.*)$', data.get('data') or '', re.S)
    name = m and storage.vision_add(base64.b64decode(m.group(2)), m.group(1), data.get('name'))
    if not name:
        return jsonify({'error': 'That is not a JPEG, PNG, WebP or GIF image'}), 400
    return jsonify({'name': name})


@app.route('/api/vision/<name>', methods=['DELETE'])
def delete_vision(name):
    if not storage.vision_remove(name):
        return jsonify({'error': 'No such photo'}), 404
    return jsonify({'ok': True})


@app.route('/vision/<name>')
def vision_file(name):
    if not storage.VISION_NAME.match(name):
        return jsonify({'error': 'No such photo'}), 404
    return send_from_directory(os.path.abspath(storage.VISION_DIR), name)


# AN IMAGE PASTED INTO A DOCUMENT (2026-11-09): a data URL through the one
# JSON door, like Vision's, answered with the address the markdown links to.
@app.route('/api/doc-images', methods=['POST'])
def post_doc_image():
    data = request.get_json() or {}
    m = re.match(r'^data:([\w/+.-]+);base64,(.*)$', data.get('data') or '', re.S)
    name = m and storage.save_photo(storage.DOC_IMAGE_DIR, base64.b64decode(m.group(2)), m.group(1))
    if not name:
        return jsonify({'error': 'That is not a JPEG, PNG, WebP or GIF image'}), 400
    return jsonify({'url': '/doc-images/' + name}), 201


@app.route('/doc-images/<name>')
def doc_image_file(name):
    if not storage.VISION_NAME.match(name):
        return jsonify({'error': 'No such image'}), 404
    return send_from_directory(os.path.abspath(storage.DOC_IMAGE_DIR), name)


@app.route('/api/timezones')
def get_timezones():
    return jsonify(VALID_TIMEZONES)


def _build_occurrences(events):
    # Modified instances of recurring events (RECURRENCE-ID) share the master's
    # uid; they replace the expanded occurrence at their original start time
    # A CANCELLED instance still supersedes — that is how it removes the
    # occurrence it replaces — and is then not drawn itself (below).
    superseded = {(ev['uid'], aggregator._fmt(ev['recurrence_id']))
                  for ev in events if ev.get('recurrence_id')}
    by_key = {}
    for ev in events:
        # Cancelled in Google: gone, whether a whole event or one occurrence.
        if ev.get('cancelled'):
            continue
        uid = ev['uid']
        summary = ev['summary']
        dtstart = ev['dtstart']
        dtend = ev['dtend']
        rrule = ev['rrule']
        allday = 1 if ev.get('allday') else 0
        # The location and the description belong to the EVENT, so every
        # expanded occurrence carries the master's — and a modified instance
        # (RECURRENCE-ID) brings its own, since it supersedes that occurrence
        # here anyway. One dict shape, so replace_source_events reads the same
        # keys whichever branch built the row.
        extra = {'location': ev.get('location'), 'description': ev.get('description')}
        if rrule:
            duration = dtend - dtstart
            # Occurrences deleted from the series in Google (EXDATE).
            removed = {aggregator._fmt(x) for x in ev.get('exdates') or []}
            for s, e in aggregator.expand_rrule(rrule, dtstart, duration):
                if (uid, s) in superseded or s in removed:
                    continue
                by_key.setdefault((uid, s), dict(extra, uid=uid, summary=summary,
                                                 start=s, end=e, allday=allday))
        else:
            start = aggregator._fmt(dtstart)
            by_key[(uid, start)] = dict(extra, uid=uid, summary=summary,
                                        start=start, end=aggregator._fmt(dtend),
                                        allday=allday)
    return list(by_key.values())


def _rebuild_source(source):
    events = fetch_gcal(source['url'])
    occurrences = _build_occurrences(events)
    storage.replace_source_events(source['id'], occurrences, datetime.now().isoformat())


# A feed that fails KEEPS its last copy — and SAYS so (2026-09-30). Google
# answers 429 to a feed fetched too often, and this used to swallow it: the
# refresh returned 200, the deleted events stayed, and the button read as
# broken. Returns the refusal, or None.
def _rebuild_source_safe(source):
    try:
        _rebuild_source(source)
    except Exception as e:
        print(f"calendar {source.get('name')!r} not refreshed: {e}")
        return {'name': source.get('name') or 'a calendar', 'error': str(e)}
    return None


@app.route('/api/gcal')
def get_gcal():
    return jsonify(storage.get_gcal_events())


# MOVING A FETCHED EVENT is a local nudge, never a write to Google (2026-08-24,
# Quentin's instruction). Google stays the source of truth — the app may only
# create and, as the undo, delete what it created — so the moved time lives
# beside the mirror and the event draws with a darker outline to say the two
# now disagree. No date default: the client sends the occurrence's own ISO
# times, so there is no day for this route to guess.
@app.route('/api/gcal/moves', methods=['POST', 'DELETE'])
def gcal_move():
    d = request.get_json(force=True) or {}
    uid, start = d.get('uid'), d.get('start')
    if not uid or not start:
        return jsonify({'error': 'uid and start are required'}), 400
    if request.method == 'DELETE':
        storage.clear_gcal_move(uid, start)
        return jsonify({'ok': True})
    new_start, new_end = d.get('new_start'), d.get('new_end')
    # Full ISO datetimes sort chronologically as strings — this is not the
    # banned HH:MM comparison, which is only right inside one day.
    if not new_start or not new_end or new_end <= new_start:
        return jsonify({'error': 'new_start and new_end must be a real span'}), 400
    storage.set_gcal_move(uid, start, new_start, new_end)
    return jsonify({'ok': True})


def _refresh_all_calendars():
    sources = storage.get_calendar_sources()
    if not sources:
        return []
    with ThreadPoolExecutor(max_workers=len(sources)) as ex:
        return [f for f in ex.map(_rebuild_source_safe, sources) if f]


# THE CALENDAR REFRESHES ITSELF HOURLY (2026-11-27, Quentin's instruction).
# It used to be fetched only when a device opened the app 6h after its last
# refresh, or on ↻ — so a day with the laptop left open never saw an event
# added on the phone. The feeds are secret iCal addresses, which have no push
# channel (that needs the Calendar API and a public webhook), so this is a
# timer. Hourly is well under Google's 429 threshold, and Google's own
# publishing of a secret feed lags by hours anyway. The first run waits, so
# launch is the day first. Pages pick the result up on focus and on the hour
# (refreshGcalEvents), reading the db, never Google.
GCAL_REFRESH_S = 3600


def _gcal_refresh_loop():
    while True:
        time.sleep(GCAL_REFRESH_S)
        try:
            failed = _refresh_all_calendars()
            if failed:
                print(f'calendar refresh: {len(failed)} feed(s) kept their last copy')
        except Exception as e:
            print(f'calendar refresh failed: {e}')


if not os.environ.get('PT_SERVER'):
    threading.Thread(target=_gcal_refresh_loop, daemon=True).start()


@app.route('/api/gcal/refresh', methods=['POST'])
def refresh_gcal():
    failed = _refresh_all_calendars()
    return jsonify({'events': storage.get_gcal_events(), 'failed': failed})


# Calendar WRITES (2026-08-11). Config-gated: gcal_write_calendar_id names the
# Google calendar (shared with the service account), gcal_write_source_id the
# local calendar_source whose feed mirrors it (where the optimistic insert
# lands), gcal_credentials_path the service-account JSON. Creates only —
# gcal stays a read-only mirror for everything fetched; the one thing the app
# may delete on Google is an event it created itself, and only as the undo.
def _gcal_write_conf():
    return (config.get('gcal_write_calendar_id'),
            config.get('gcal_credentials_path', 'credentials.json'),
            config.get('gcal_write_source_id'))


@app.route('/api/gcal/events', methods=['POST'])
def post_gcal_event():
    cal_id, creds, src = _gcal_write_conf()
    if not cal_id or not os.path.exists(creds):
        return jsonify({'error': 'Calendar writes not configured: set '
                        'gcal_write_calendar_id in config.json and put the '
                        f'service-account JSON at {creds}'}), 400
    data = request.get_json()
    summary = (data.get('summary') or '').strip()
    day, start, end = data.get('date'), data.get('start'), data.get('end')
    if not summary or not day or not start:
        return jsonify({'error': 'summary, date and start are required'}), 400
    start_dt = datetime.strptime(f'{day}T{start}', '%Y-%m-%dT%H:%M')
    end_dt = (datetime.strptime(f'{day}T{end}', '%Y-%m-%dT%H:%M')
              if end else start_dt + timedelta(minutes=60))
    # An end at/before the start reads as past midnight, same rule as sleep
    # deadlines.
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    try:
        created = aggregator.create_gcal_event(creds, cal_id, summary,
                                               start_dt, end_dt)
    except Exception as e:
        return jsonify({'error': f'Google refused the write: {e}'}), 502
    if src:
        storage.insert_gcal_event(src, created['uid'], summary,
                                  start_dt.strftime('%Y-%m-%dT%H:%M:%S'),
                                  end_dt.strftime('%Y-%m-%dT%H:%M:%S'))
    return jsonify(created)


@app.route('/api/gcal/events/<event_id>', methods=['DELETE'])
def delete_gcal_event_route(event_id):
    cal_id, creds, src = _gcal_write_conf()
    if not cal_id or not os.path.exists(creds):
        return jsonify({'error': 'Calendar writes not configured'}), 400
    try:
        aggregator.delete_gcal_event(creds, cal_id, event_id)
    except Exception as e:
        return jsonify({'error': f'Google refused the delete: {e}'}), 502
    uid = request.args.get('uid', '')
    if src and uid:
        storage.delete_gcal_event_by_uid(src, uid)
    return jsonify({'ok': True})


@app.route('/api/dismissals')
def get_dismissals():
    return jsonify(storage.get_timeline_dismissals())


@app.route('/api/dismissals', methods=['POST'])
def add_dismissal():
    data = request.get_json()
    storage.add_timeline_dismissal(data['type'], data['key'])
    return '', 204


@app.route('/api/dismissals', methods=['DELETE'])
def remove_dismissal():
    data = request.get_json()
    storage.remove_timeline_dismissal(data['type'], data['key'])
    return '', 204


@app.route('/api/calendars')
def get_calendars():
    return jsonify(storage.get_calendar_sources())


@app.route('/api/calendars', methods=['POST'])
def post_calendar():
    data = request.get_json()
    url = (data.get('url') or '').strip()
    color = data.get('color') or _SEED_PALETTE[0]
    if not url:
        return jsonify({'error': 'url is required'}), 400
    try:
        name, events = aggregator.fetch_gcal_named(url)
    except Exception:
        return jsonify({'error': 'Could not fetch a valid iCal feed from that URL'}), 400
    if not name:
        name = 'Untitled calendar'
    source = storage.create_calendar_source(name, url, color)
    occurrences = _build_occurrences(events)
    storage.replace_source_events(source['id'], occurrences, datetime.now().isoformat())
    return jsonify({'source': source, 'count': len(occurrences)}), 201


@app.route('/api/calendars/<int:id>', methods=['PATCH'])
def patch_calendar(id):
    data = request.get_json()
    kwargs = {k: data[k] for k in ('name', 'color', 'active') if k in data}
    source = storage.update_calendar_source(id, **kwargs)
    return jsonify(source)


@app.route('/api/calendars/<int:id>', methods=['DELETE'])
def delete_calendar(id):
    storage.delete_calendar_source(id)
    return '', 204


@app.route('/api/sheets')
def get_sheets():
    return jsonify(storage.get_deadlines())


# The academic feed (2026-09-03). Rows the sheet marks outstanding become real
# pool items in their own area, and ticking one off in the app ticks the DONE
# checkbox in the sheet.
#
# Config-gated on THREE keys because it needs all three to mean anything:
# the file id, the tab, and the service-account JSON (shared with the sheet as
# an EDITOR — read access cannot tick). Without them the route says what is
# missing rather than failing somewhere further in.
def _sheets_feed_conf():
    return (config.get('sheets_id', ''), config.get('sheets_tab', ''),
            config.get('gcal_credentials_path', 'credentials.json'),
            config.get('sheets_area', ''))


def _sheets_missing(sheet_id, tab, creds):
    if not sheet_id or not tab:
        return ('Sheet feed not configured: set sheets_id and sheets_tab in '
                'Settings -> Connections')
    if not os.path.exists(creds):
        return (f'Sheet feed needs the service-account JSON at {creds}, and '
                f'the sheet shared with that address as an Editor')
    return None


@app.route('/api/sheets/refresh', methods=['POST'])
def refresh_sheets():
    # The published-CSV feed still fills the deadline list; it needs no auth
    # and nothing about it changed.
    url = config.get('sheets_url', '')
    if url:
        try:
            storage.upsert_deadlines(fetch_sheets(url))
        except Exception as exc:
            print('sheets csv refresh failed:', exc)

    sheet_id, tab, creds, area = _sheets_feed_conf()
    missing = _sheets_missing(sheet_id, tab, creds)
    if missing:
        return jsonify({'error': missing, 'seeded': 0, 'retracted': 0}), 400
    try:
        feed = fetch_sheets_tab(creds, sheet_id, tab)
    except Exception as exc:
        return jsonify({'error': f'{type(exc).__name__}: {exc}'}), 502
    storage.upsert_deadlines(feed['rows'])
    result = storage.seed_sheets_items(feed, area)
    _touch_and_sync_inbox()
    return jsonify(result)


@app.route('/api/sheets/<int:row_index>/done', methods=['PATCH'])
def patch_sheets_done(row_index):
    storage.mark_deadline_done(row_index)
    return jsonify({})


# The block calendar as an .ics file, handed to the CLIENT to save through its
# one download door (saveDownload). It used to be written into the SERVER's
# ~/Downloads, which on the VM is nobody's Downloads folder.
EXPORT_DAYS = 8 * 7


@app.route('/api/blocks/export.ics')
def export_blocks_ics():
    first = date_cls.today()
    days = [first + timedelta(days=n) for n in range(EXPORT_DAYS)]
    return Response(aggregator.blocks_ics(
        [(d, storage.block_segments_for(d.isoformat())) for d in days]),
        mimetype='text/calendar')


# --- Block Feedback ---

@app.route('/api/journal')
def get_journal():
    today = date_cls.today().isoformat()
    return jsonify({
        'days': storage.get_journal_days(),
        'habit': storage.get_habit_week_for(today),
        'habits': storage.list_habit_weeks(),
    })


@app.route('/api/journal/<date>', methods=['PATCH'])
def patch_journal(date):
    data = request.get_json() or {}
    fields = {}
    if 'bottleneck' in data:
        fields['bottleneck'] = data['bottleneck'] or ''
    if 'problem' in data:
        fields['problem'] = data['problem'] or ''
    if 'active_experiment' in data:
        fields['active_experiment'] = data['active_experiment'] or ''
    if 'rating' in data:
        r = data['rating']
        if r in ('', None):
            fields['rating'] = None
        else:
            try:
                r = int(r)
            except (TypeError, ValueError):
                return jsonify({'error': 'rating must be 1-7'}), 400
            if not 1 <= r <= 7:
                return jsonify({'error': 'rating must be 1-7'}), 400
            fields['rating'] = r
    if 'habit_mark' in data:
        m = data['habit_mark']
        if m in ('', None):
            fields['habit_mark'] = None
        elif m in ('ehh', 'good', 'great'):
            fields['habit_mark'] = m
        else:
            return jsonify({'error': 'habit_mark must be ehh, good, or great'}), 400
    row = storage.upsert_journal_day(date, fields)
    return jsonify(row)


# --- Habits and their experiments ---
#
# Three surfaces, one write class each (the lens rule, applied to habits):
# the NIGHTLY journal step makes marks, the WEEKLY review passes verdicts,
# the JOURNAL tab reads everything. No Settings page — deciding happens in
# the review, so a fourth surface would just restate these.

@app.route('/api/habits')
def get_habits_route():
    # THE DAY IS THE CALLER'S. The nightly runner sends the run's pinned day,
    # so a night finished at 00:20 reads the marks it made and the experiment
    # it was run under rather than the ones belonging to the day that has just
    # started. A route default is for READS with no surface behind them.
    today = request.args.get('date') or date_cls.today().isoformat()
    return jsonify(dict(storage.get_habits_overview(today),
                        experiments=dict(storage.get_habit_experiments_overview(today),
                                         on_day=storage.experiment_on(today)),
                        marks_today=storage.habit_marks_for(today)))


@app.route('/api/habits', methods=['POST'])
def post_habit():
    content = (request.get_json() or {}).get('content', '').strip()
    if not content:
        return jsonify({'error': 'content is required'}), 400
    return jsonify(storage.create_habit(content, date_cls.today().isoformat())), 201


@app.route('/api/habits/<int:id>', methods=['PATCH'])
def patch_habit(id):
    data = request.get_json() or {}
    status = data.get('status')
    # 'forming' is how a verdict is undone; the other two are conclusions.
    if status not in ('forming', 'graduated', 'dropped'):
        return jsonify({'error': 'status must be forming, graduated or dropped'}), 400
    row = storage.set_habit_status(id, status, (data.get('verdict') or '').strip() or None)
    if not row:
        return jsonify({'error': 'no such habit'}), 404
    return jsonify(row)


@app.route('/api/habits/<int:id>/mark', methods=['POST'])
def post_habit_mark(id):
    data = request.get_json() or {}
    date = data.get('date') or date_cls.today().isoformat()
    kwargs = {}
    if 'mark' in data:
        if data['mark'] not in ('ehh', 'good', 'great', None):
            return jsonify({'error': 'mark must be ehh, good or great'}), 400
        kwargs['mark'] = data['mark']
    if 'effort' in data:
        if data['effort'] not in ('auto', 'deliberate', None):
            return jsonify({'error': 'effort must be auto or deliberate'}), 400
        kwargs['effort'] = data['effort']
    return jsonify(storage.mark_habit_day(id, date, **kwargs))


@app.route('/api/habit-experiments', methods=['POST'])
def post_habit_experiment():
    content = (request.get_json() or {}).get('content', '').strip()
    if not content:
        return jsonify({'error': 'content is required'}), 400
    row = storage.create_habit_experiment(content, date_cls.today().isoformat())
    if row is None:
        return jsonify({'error': 'an experiment is already running — resolve it first'}), 409
    return jsonify(row), 201


@app.route('/api/habit-experiments/<int:id>', methods=['PATCH'])
def patch_habit_experiment(id):
    data = request.get_json() or {}
    # Reword the running one — same variable, said better.
    if 'content' in data:
        content = (data.get('content') or '').strip()
        if not content:
            return jsonify({'error': 'content is required'}), 400
        row = storage.rename_habit_experiment(id, content)
        # Only a RUNNING one can be reworded, and the write says whether it was:
        # a 200 with the untouched row used to mean "reworded" to every caller.
        return jsonify(row) if row else (
            jsonify({'error': 'not running — nothing was reworded'}), 409)
    if 'resolution' in data:
        # The resolution is the EVIDENCE the weekly review judges, so an empty
        # one is refused rather than stored: a blank line reaches the review as
        # "resolved: —", which is the one thing the queue cannot act on. The
        # sheet asks for it and says so; this is the lock behind the sheet.
        resolution = (data.get('resolution') or '').strip()
        if not resolution:
            return jsonify({'error': 'one line on how it resolved is required'}), 400
        # WHICH DAY it resolved on comes from the surface that knows: the nightly
        # routine sends its pinned run day, so an experiment ended at 00:20
        # resolves on the night it belonged to rather than on the day that just
        # started. Same day stamps the one that replaces it — the two halves of
        # one act cannot disagree about when it happened.
        day = data.get('date') or date_cls.today().isoformat()
        row = storage.resolve_habit_experiment(id, resolution, day)
        if not row:
            return jsonify({'error': 'not running — it was already ended'}), 409
        # Dropping happens AT NIGHT as well as at the review: an experiment you
        # already know was a dead end should not have to sit in the review queue
        # to be closed. Resolve-then-evaluate, so there is one lifecycle rather
        # than a second way to end one. 'drop' spends no promotion slot.
        if data.get('outcome') == 'drop':
            out = storage.evaluate_habit_experiment(id, 'drop', day)
            row = (out or {}).get('experiment') or row
        # ENDING ONE AND STARTING THE NEXT IS ONE ACT (2026-08-19, Quentin's
        # instruction): the night you close an experiment is the night you
        # decide tomorrow's, and one-at-a-time means the new one can only be
        # started after this one is closed. Done HERE rather than as a second
        # client call so the ordering is the server's and every surface that
        # ends an experiment gets the same door — and so a start that lands
        # while the end failed is impossible.
        # TOMORROW'S EXPERIMENT STARTS TOMORROW, which is what it is called.
        # Starting it on the day the last one ended made two experiments true
        # of one day, and the night you had just written — its observation and
        # its 1-7, which are the ENDED one's instrument — was captioned with
        # the one that had not run yet. `storage.experiment_on` is what reads
        # the answer back; this is the write that makes it unambiguous.
        nxt = (data.get('next') or '').strip()
        tomorrow = (date_cls.fromisoformat(day) + timedelta(days=1)).isoformat()
        row['next_experiment'] = storage.create_habit_experiment(nxt, tomorrow) if nxt else None
        return jsonify(row)
    outcome = data.get('outcome')
    if outcome == 'resolved':
        # The undo half of an evaluation.
        storage.unevaluate_habit_experiment(id)
        return jsonify({'ok': True})
    if outcome not in ('extend', 'habit', 'drop'):
        return jsonify({'error': 'outcome must be extend, habit or drop'}), 400
    out = storage.evaluate_habit_experiment(id, outcome)
    if out is None:
        return jsonify({'error': 'only a resolved experiment can be evaluated'}), 404
    if out.get('error') == 'promoted':
        return jsonify({'error': 'one promotion per week — this week\'s is already taken'}), 409
    return jsonify(out)


@app.route('/api/habit-experiments/<int:id>/reopen', methods=['POST'])
def reopen_habit_experiment_route(id):
    out = storage.reopen_habit_experiment(id)
    if not out:
        return jsonify({'error': 'no such experiment'}), 404
    if out.get('error'):
        return jsonify(out), 409
    return jsonify(out)


# --- GTD weekly review ---

@app.route('/api/gtd-review')
def get_gtd_review():
    review = storage.get_gtd_review(request.args.get('week'))
    review['counts'] = storage.get_gtd_review_counts()
    review['habit'] = storage.get_habit_week_for(date_cls.today().isoformat())
    return jsonify(review)


@app.route('/api/gtd-review/finish', methods=['POST'])
def post_gtd_review_finish():
    data = request.get_json()
    week = data.get('week')
    if not week:
        return jsonify({'error': 'week is required'}), 400
    result = storage.finish_gtd_review(week, (data.get('note') or '').strip())
    # Finishing the review starts the habit week: an optional habit runs from
    # this week_start_date until the next one, rated daily on the sleep-QR form.
    habit = (data.get('habit') or '').strip()
    if habit:
        storage.set_habit_week(week, habit)
        result['habit'] = habit
    return jsonify(result)


# --- Observations ---

@app.route('/api/observations')
def list_observations():
    since = request.args.get('since')
    return jsonify(storage.get_observations(since))


@app.route('/api/observations', methods=['POST'])
def create_observation():
    data = request.get_json()
    if not data.get('kind'):
        return jsonify({'error': 'kind is required'}), 400
    result = storage.create_observation(data)
    return jsonify(result), 201


_YMD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


# --- Accountability (local since 2026-08-08; was a Cloudflare Worker) ---
#
# These were proxies to /admin/* on the Worker. The judge and the scan
# endpoint now share this database, so they are ordinary reads and writes and
# the authenticated HTTP hop is gone. The RESPONSE SHAPES are unchanged —
# app.js reads days_of_week, weekly_windows, today_override and
# pending_changes off each node, and the QR manager is built around them.

def _node_payload(node, today):
    ov = storage.qr_get_override(node['id'], today)
    # `schedule_label` and `day_windows` come from the SAME resolution the judge
    # uses (qr_judge.resolve_window), so the panel, the timeline and the judge
    # cannot disagree about when a gate runs. The client is never handed a rule.
    resolve, _ = storage.schedule_resolver()
    label = _schedule_label(node)
    # A pending change to the schedule is a UID in the table, which is unreadable
    # on a sheet. The server knows what it means, so it says it here.
    pending = storage.qr_get_pending_changes(node['id'])
    for p in pending:
        if p['field'] == 'source_uid':
            new_src = resolve(p['new_value'])
            if new_src:
                try:
                    p['new_label'] = schedule.describe(new_src, resolve)
                except schedule.Cycle:
                    p['new_label'] = 'a schedule that refers to itself'
    # THE SERVER RENDERS THE CLOCK TIME, both here and in the day read-out.
    # qr_scan.scanned_at is UTC by design (the judge matches windows in UTC),
    # and two client sites were slicing HH:MM straight out of it — so a tap at
    # 01:21 local drew as "scanned 05:21" on a row describing a window written
    # in local time. Same fix as everywhere else: one function resolves it, the
    # client prints what it is given.
    state_now = storage.qr_node_day_state(node['id'], today)
    if state_now.get('scan'):
        state_now = dict(state_now, scan=dict(
            state_now['scan'],
            local_time=_scan_local_hhmm(state_now['scan']['scanned_at'])))
    return dict(node,
                today_override=ov,
                today_state=state_now,
                schedule_label=label,
                # The schedule as the sheet's rows (several, since 2026-11-05),
                # or None for one the sheet cannot write back as it is.
                schedule_rows=schedule.weekly_rows(resolve(node.get('source_uid')), resolve)
                if node.get('source_uid') else None,
                day_windows=storage.qr_gate_day_windows(node),
                pending_changes=pending,
                tags=_tag_payloads(node['id']),
                # The weekdays a TAG-ONLY gate runs that no live, keyed tag
                # clears — the judge's answer, so the sheet can say which
                # schedule row is bare instead of working it out.
                tags_uncovered=qr_judge.uncovered_days(
                    node, storage.qr_tags_for_node(node['id']),
                    {u.upper() for u in ntag.load_keys()}),
                tap_url=_tap_url())


def _tap_url():
    # What to write to a tag: the scan URL's host with /t and the two mirror
    # placeholders the tag overwrites on every tap. Derived from the SAME config
    # value the scan links use, so there is one host to be wrong.
    base = (_gate_scan_url() or '').rstrip('/')
    if not base:
        return ''
    # gate_scan_url points at the /scan half; the tap route is its sibling.
    root = base[:-len('/scan')] if base.endswith('/scan') else base
    return root + '/t?e=' + '0' * 32 + '&c=' + '0' * 16


def _tag_payloads(node_id):
    # A gate's ASSIGNMENTS, each carrying its tag's name and UID. Whether the
    # tag's KEYS are set, never what they are — the same contract /api/config
    # keeps for the Beeminder token. A tag with no keys can never verify a tap,
    # so saying so is the difference between "it is not working" and "I never
    # finished setting it up".
    keys = ntag.load_keys()
    every = storage.qr_all_tags()
    out = []
    for t in storage.qr_tags_for_node(node_id):
        # The other gates the same tag clears: one tap clears them all.
        also = [r['node_label'] for r in every
                if r['tag_id'] == t['tag_id'] and r['node_id'] != node_id]
        days_pending = storage.qr_tag_days_pending(t['id'])
        out.append(dict(t, keys_set=t['uid'].upper() in keys, also_on=also,
                        pending_live_at=storage.qr_tag_pending(t['id']),
                        pending_days=days_pending[0] if days_pending else None,
                        pending_days_at=days_pending[1] if days_pending else None))
    return out


@app.route('/api/gates/billing')
def get_gates_billing():
    # Everything the Gates panel needs to show the money state, and nothing it
    # could use to LEAK it: the token is never returned, only whether it works
    # and who it bills. Reading this performs one Beeminder call, so it is a
    # deliberate fetch rather than part of loadAll.
    storage.qr_ensure_charge_columns()
    s = qr_judge.charge_settings()
    today = date_cls.today()
    week_from = (today - timedelta(days=6)).isoformat()
    labels = {n['id']: n['label'] for n in storage.qr_get_nodes()}
    return jsonify({
        # ONE SWITCH (2026-10-01): armed or not. `live` is armed AND the
        # credentials are there — what it takes for money to move at all.
        'live': s['live'],
        'armed_at': s['armed_at'],
        'cap_cents': s['cap_cents'],
        'default_cents': s['default_cents'],
        'fee_cents': s['fee_cents'],
        # Gates missed in a row, and what the next commitment will stake.
        'streak': s['streak'],
        'stake_cents': qr_judge.stake_cents(s),
        'spent_cents': storage.qr_weekly_spent_cents(today.isoformat()),
        'judge_last_run': (storage.get_settings() or {}).get('gate_judge_last_run'),
        'token': qr_judge.verify_token() if request.args.get('verify') else None,
        'has_token': bool(s['token']),
        # The USERNAME is not a secret and the panel has to show who would be
        # billed. Only the token is withheld.
        'user': s['user'],
        'has_user': bool(s['user']),
        'recent': storage.qr_charge_rows_between(week_from, today.isoformat()),
        # WHAT IS AT STAKE, before it costs anything: today's and tomorrow's
        # commitments, sealed or still provisional (see qr_judge, THE
        # COMMITMENT). A day not listed here cannot be charged.
        'commitments': [dict(c, sealed=bool(c['sealed_at']),
                             label=labels.get(c['node_id'], f'gate {c["node_id"]}'))
                        for c in storage.qr_commitments_between(
                            today.isoformat(), (today + timedelta(days=1)).isoformat())]
        + _plan_commitments(today),
        # Claude Code on the desktop, which a photo gate's proof needs.
        'photo_judge': qr_judge.photo_judge_status(),
    })


# A photo gate still to be judged, in the shape the At stake list reads.
def _plan_commitments(today):
    clock = lambda m: '%02d:%02d' % divmod(m % 1440, 60)
    return [{'date': g['date'], 'label': 'Photo · ' + g['title'],
             'window_start': clock(g['start_min']), 'window_end': clock(g['end_min']),
             'offset_days': g['end_min'] // 1440, 'staked_cents': g['staked_cents'],
             'sealed': bool(g['sealed_at']), 'sealed_at': g['sealed_at']}
            for g in storage.plan_gates_between(today.isoformat(),
                                                (today + timedelta(days=1)).isoformat())
            if g['charge_status'] is None]


@app.route('/api/gates/billing', methods=['PATCH'])
def patch_gates_billing():
    # The switch and the three amounts. The TOKEN is not among them by design:
    # it lives in config.json so that no request can read it back.
    data = request.get_json() or {}
    change = {k: data[k] for k in ('gate_weekly_cap_cents', 'gate_charge_cents', 'gate_card_fee_cents')
              if k in data}
    if 'armed' in data or 'gate_charging_live' in data:
        change['armed'] = data.get('armed', data.get('gate_charging_live'))
    refusal = qr_judge.billing_lock_refusal(change)
    if refusal:
        return jsonify({'error': refusal}), 409
    allowed = {
        'gate_weekly_cap_cents': lambda v: str(max(0, int(v))),
        'gate_charge_cents': lambda v: str(max(0, int(v))),
        'gate_card_fee_cents': lambda v: str(max(0, int(v))),
    }
    for key, clean in allowed.items():
        if key in data:
            storage.set_setting(key, clean(data[key]))
    # THE SWITCH is the arming stamp and nothing else. Re-arming keeps the
    # original stamp: it says WHEN it was armed, not when it was last pressed.
    # `gate_charging_live` is the old name for the same switch, still honoured
    # so a page loaded before the change can always turn charging OFF.
    key = 'armed' if 'armed' in data else ('gate_charging_live'
                                           if 'gate_charging_live' in data else None)
    if key:
        if data[key]:
            if not (storage.get_settings() or {}).get('gate_charging_armed_at'):
                storage.set_setting('gate_charging_armed_at',
                                    datetime.now().isoformat(timespec='seconds'))
        else:
            storage.set_setting('gate_charging_armed_at', '')
    # The Beeminder credential goes to config.json, NOT the setting table: the
    # db is dumped to backups/ and pushed to object storage, and a bearer token
    # that can move money does not belong in a backup set. An empty string
    # means "leave it alone", so saving the username can't wipe the token.
    creds = {k: str(data[k]).strip() for k in ('beeminder_auth_token', 'beeminder_user')
             if str(data.get(k) or '').strip()}
    if creds:
        _update_config(creds)
    return jsonify(qr_judge.charge_settings() | {'token': None, 'user': None})


# ── config.json, from inside the app (2026-08-16) ─────────────
#
# These values used to be reachable only over ssh, so in practice they were set
# once and never corrected. The keys are an ALLOWLIST, not whatever happens to
# be in the file: a config.json that arrives with something unknown in it keeps
# it untouched, and nothing the app does not read can be written from here.
#
# `secret` is the whole reason this needs care. A secret is WRITE-ONLY — the
# GET reports only whether one is set, never a value, not even masked, because
# a mask still has to travel. The db is dumped to backups/ and pushed off-box,
# which is why the token lives in this file and not in `setting`; sending it to
# a client would undo that on the wire instead of in the backup.
# A word, not an empty string: for a secret, empty already means "unchanged".
CLEAR_SENTINEL = '__clear__'

CONFIG_KEYS = [
    {'key': 'beeminder_user', 'label': 'Beeminder user',
     'hint': 'the account the gates bill'},
    {'key': 'beeminder_auth_token', 'label': 'Beeminder token', 'secret': True,
     'hint': 'moves real money — write-only, never shown again'},
    {'key': 'gate_scan_url', 'label': 'Scan URL',
     'hint': 'where a gate\'s QR link points'},
    {'key': 'app_url', 'label': 'App URL',
     'hint': 'the stable link to this app, shown in Settings -> About'},
    {'key': 'sheets_url', 'label': 'Sheets URL',
     'hint': 'published-CSV feed, read only (the deadline list)'},
    {'key': 'sheets_id', 'label': 'Sheets file id',
     'hint': 'the id out of the spreadsheet URL — needed to TICK rows back, '
             'which a published CSV cannot do'},
    {'key': 'sheets_tab', 'label': 'Sheets tab',
     'hint': 'which tab the pool seeds from, e.g. TL26B'},
    {'key': 'sheets_area', 'label': 'Sheets area',
     'hint': 'the area seeded rows file under (its domain follows); blank = '
             'the default area'},
    {'key': 'gcal_credentials_path', 'label': 'Google credentials',
     'hint': 'path to the service-account JSON'},
    {'key': 'gcal_write_calendar_id', 'label': 'Calendar to write to',
     'hint': 'the one calendar the app may create events in'},
    {'key': 'gcal_write_source_id', 'label': 'Write-back source',
     'hint': 'which local calendar those events belong to'},
    {'key': 'autohotkey_path', 'label': 'AutoHotkey', 'hint': 'path to AutoHotkey.exe (Windows)'},
    {'key': 'arrival_token', 'label': 'Arrival token', 'secret': True,
     'hint': 'the shared secret the phone sends to /api/arrival — arrivals are '
             'refused until it is set'},
    {'key': 'notify_kind', 'label': 'Notify via',
     'hint': 'ntfy (free, the topic name is the only secret) or pushover'},
    {'key': 'notify_url', 'label': 'Notify URL',
     'hint': 'the ntfy topic URL, or https://api.pushover.net/1/messages.json'},
    {'key': 'notify_token', 'label': 'Notify token', 'secret': True,
     'hint': 'pushover only'},
    {'key': 'notify_user', 'label': 'Notify user',
     'hint': 'pushover only'},
    {'key': 'notify_live', 'label': 'Notifications live',
     'hint': 'blank = dry run: nothing is sent, neither arrivals nor photo gates'},
    {'key': 'geocode_user_agent', 'label': 'Geocoder contact',
     'hint': 'OpenStreetMap requires a real contact, e.g. "qpa (you@example.com)" '
             '— address search is off until it is set'},
]
_CONFIG_BY_KEY = {c['key']: c for c in CONFIG_KEYS}


@app.route('/api/config')
def get_config():
    out = []
    for spec in CONFIG_KEYS:
        row = dict(spec)
        if spec.get('secret'):
            # Whether it is set, never what it is.
            row['set'] = bool(str(config.get(spec['key']) or '').strip())
        else:
            row['value'] = config.get(spec['key']) or ''
        out.append(row)
    return jsonify(out)


@app.route('/api/config', methods=['PATCH'])
def patch_config():
    data = request.get_json() or {}
    values, cleared = {}, []
    for key, raw in data.items():
        spec = _CONFIG_BY_KEY.get(key)
        if not spec:
            continue
        text = '' if raw is None else str(raw).strip()
        if spec.get('secret'):
            # Blank means LEAVE IT ALONE — the field renders empty every time
            # (there is nothing to render), so saving the row next to it must
            # not wipe the token. Clearing is a deliberate, separate word.
            if text == CLEAR_SENTINEL:
                cleared.append(key)
            elif text:
                values[key] = text
        elif text == CLEAR_SENTINEL or text == '':
            cleared.append(key)
        else:
            values[key] = text
    if cleared:
        values.update({k: '' for k in cleared})
    refusal = qr_judge.billing_lock_refusal({k: values[k] for k in ('beeminder_auth_token', 'beeminder_user')
                                             if k in values})
    if refusal:
        return jsonify({'error': refusal}), 409
    if values:
        # CASCADE (ledger_test): sheets_item_seed rows are ADDRESSES into one
        # tab. Point the app at a different tab and every remembered row number
        # refers to a sheet nothing reads any more, so they are dropped before
        # the new tab can seed over them. The seeded ITEMS stand — they are
        # real outstanding work, and a config edit is not a reason to delete
        # somebody's actions.
        old_tab = (config.get('sheets_tab') or '').strip()
        if 'sheets_tab' in values and values['sheets_tab'].strip() != old_tab:
            storage.clear_sheets_seeds(old_tab)
        _update_config(values)
    return get_config()



@app.route('/api/accountability/nodes', methods=['GET', 'POST'])
def accountability_nodes():
    today = date_cls.today().isoformat()
    if request.method == 'POST':
        d = request.get_json() or {}
        # 43 chars of URL-safe base64, the same shape the Worker minted: the
        # token IS the scan credential, so it has to be unguessable.
        token = secrets.token_urlsafe(32)
        # A gate created FROM the picker arrives with a source and no window
        # fields. Those columns are still the fallback (and the Worker-side copy
        # reads them), so they are derived from the source rather than guessed.
        if d.get('source_uid'):
            d = dict(d, **storage.qr_windows_from_source(d['source_uid']))
        node_id = storage.qr_create_node(
            d.get('label', 'Untitled'), token,
            d.get('window_start', '09:00'), d.get('window_end', '10:00'),
            d.get('window_end_offset_days') or 0,
            d.get('geofence_lat'), d.get('geofence_lng'), d.get('geofence_radius_m'),
            d.get('days_of_week') or '0123456', d.get('weekly_windows'),
            # Stamped HERE, where a gate is born, on this box's clock — never
            # from the body. qr_judge.opened_before_created reads it.
            created_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        # A new gate gets its schedule immediately, rather than waiting for the
        # next start-up's adoption pass.
        if d.get('source_uid'):
            storage.qr_update_node(node_id, {'source_uid': d['source_uid']})
        else:
            storage.qr_ensure_node_source(node_id)
        node = [n for n in storage.qr_get_nodes() if n['id'] == node_id][0]
        return jsonify(_node_payload(node, today)), 201
    # Land anything whose 24h is up before answering. The judge does this on its own
    # tick, but a queued DELETE has no other way to take effect on a box where
    # the timer isn't running, and the answer would keep listing a gate the
    # user already deleted. apply_at has passed either way, so nothing about
    # judgment changes.
    storage.qr_apply_due_pending_changes(datetime.now().isoformat())
    with storage.read_scope():
        return jsonify([_node_payload(n, today) for n in storage.qr_get_nodes()])


# WHAT THIS GATE IS, ON ONE DAY, out of this box's own database (2026-08-21,
# Quentin's instruction). The pill on the timeline said a label and a time; when
# a scan did not clear it there was nowhere to look, and "the app does not know
# I am in Kanji Hall" is not answerable from a label. Every number the judge
# would charge on is here, RESOLVED BY THE JUDGE'S OWN FUNCTIONS rather than
# assembled a second way: resolve_window, applies_on, day_verdict and
# scan_satisfies. A transparency surface that re-derives its answers would show
# you a day the judge does not believe in, which is worse than showing nothing.
#
# The DATE is a read default (date_cls.today()); the client sends the day it is
# looking at.
# Two weeks: long enough to see a pattern rather than a mood, short enough to
# stay one glanceable row inside a 360px popup.
HISTORY_DAYS = 14


def _gate_day_payload(node, ymd, now=None):
    now = now or datetime.now()
    # A FUTURE day is the gate as it will be then, queued changes included —
    # the same answer qr_gate_day_windows serves. A gate deleted by then is
    # off. Today and past days are unaffected: nothing queued dates to them.
    node = storage.qr_node_as_of(node, ymd) or dict(node, active=0)
    override = storage.qr_get_override(node['id'], ymd)
    applies = qr_judge.applies_on(node, ymd, override)
    skipped = bool(override and override.get('skipped'))
    start, end, offset = qr_judge.resolve_window(node, ymd, override)
    close_date = qr_judge.close_date_of(ymd, offset)
    # The judge's own bounds, never a second copy of them: on an all-day gate
    # this is the whole local day, which is what makes `in_window` below true
    # of the scans that actually counted.
    open_iso, close_iso = qr_judge.day_scan_bounds(node, ymd, (start, end, offset))
    all_day = qr_judge.is_all_day(node)

    # WHY the window is what it is. The pill shows one time; which of the four
    # layers produced it is the first thing you need when it is not the time you
    # expected. Same ladder as resolve_window, in the same order.
    if skipped:
        source = 'the day it was called off at'
    elif override:
        source = 'this day only (dragged on the timeline)'
    elif qr_judge.source_window_for(node, ymd):
        source = 'the schedule: ' + (_schedule_label(node) or 'its own rule')
    elif qr_judge.weekly_window_for(node, ymd):
        source = 'the weekly window for this weekday'
    else:
        source = 'the gate default'

    loc = None
    if node.get('geofence_lat') is not None:
        named = next((l for l in storage.get_locations()
                      if l['lat'] == node['geofence_lat']
                      and l['lng'] == node['geofence_lng']), None)
        loc = {'name': (named or {}).get('name'),
               'lat': node['geofence_lat'], 'lng': node['geofence_lng'],
               'radius_m': node.get('geofence_radius_m')}

    # EVERY scan of the day, not only the ones inside the window: a scan that
    # missed by four minutes or by forty metres is the whole answer, and
    # filtering it out leaves "nothing happened", which is a lie about the day.
    # Each one carries the distance the scan server measured it at and whether
    # it clears the gate, asked of scan_satisfies - the ONE predicate.
    # qr_scans_between is the judge's HISTORY read across every gate; this
    # needs one gate's scans with their positions, so it goes through the
    # per-node query instead. Its bounds are arguments, and the ones passed here are the
    # whole day rather than the window - which is the point.
    scans = []
    for sc in storage.qr_scans_in_window(
            node['id'], qr_judge._utc_iso(ymd, '00:00'),
            qr_judge._utc_iso(qr_judge._date_plus(ymd, 2), '00:00')):
        dist = None
        if loc and sc.get('lat') is not None:
            dist = round(qr_judge.haversine_m(sc['lat'], sc['lng'],
                                              node['geofence_lat'], node['geofence_lng']))
        why_not = qr_judge.refusal_words(node, sc, ymd)
        scans.append(dict(sc, distance_m=dist,
                          local_time=_scan_local_hhmm(sc['scanned_at']),
                          in_window=open_iso <= sc['scanned_at'] <= close_iso,
                          satisfies=why_not is None,
                          # WHY it does not count, in the judge's words
                          # (refusal_words) — never a bare "does not count".
                          why_not=why_not))

    settings = qr_judge.charge_settings()
    # WHERE THE DAY STANDS, priced. The same predicate the judge charges on
    # (day_verdict), asked of the scans inside the window — so an unjudged day
    # shows what it would cost if it ended now, and a judged one is read back
    # from its row rather than recomputed under a config that has since moved.
    in_window = [sc for sc in scans if sc['in_window']]
    passed, verdict_reason = qr_judge.day_verdict(node, ymd, in_window)
    judged = storage.qr_node_day_state(node['id'], ymd)['judged']
    if judged:
        # A frozen row decides its own day. `failure_reason` is what a row
        # MEANS (a row is not a failure any more — see qr_reserve_judgment),
        # so the pass is read off that and never off the amount.
        verdict_reason = judged.get('failure_reason')
        passed = not verdict_reason
    # 'n/a' is not a pass: nothing was committed that day (paused, off, called
    # off, or not seen coming). Served as `off` so no surface draws it as met.
    off = bool(judged) and judged.get('charge_status') == 'n/a'
    if off:
        passed = False
    # What THIS day costs: the price its commitment carries, else what one
    # would be stamped now (qr_judge.stake_cents — the miss streak).
    c = storage.qr_get_commitment(node['id'], ymd)
    stake = (c and c['staked_cents']) or qr_judge.stake_cents(settings)

    # THIS GATE'S OWN RECORD (2026-08-30, Quentin's instruction). The billing
    # panel answers "what did every gate cost me this week"; this answers "how
    # is THIS gate going", which had no home - you could see today's verdict
    # and nothing behind it. Same four-word vocabulary the pills already use,
    # so the strip and the calendar cannot describe a day differently.
    #
    # READ BACK, never recomputed: a judged day is frozen, so recomputing one
    # under today's config would show a day the judge does not believe in -
    # which is the whole reason judged_outcome exists and is asked here rather
    # than reimplemented. Days with no row (today, the future, days before the
    # gate existed) are simply absent, and the client leaves them blank rather
    # than inventing a verdict for them.
    hist_from = qr_judge._date_plus(ymd, -HISTORY_DAYS + 1)
    days = []
    charged = 0
    for r in storage.qr_judged_rows_for_node(node['id'], hist_from, ymd):
        # Its own name: this loop once reused `off`, so the LAST row of the
        # two weeks before a day decided that day's verdict.off — every day
        # within 14 of a called-off one read "called off".
        row_off = (r.get('charge_status') or '') == 'n/a'
        days.append({
            'date': r['date'],
            # 'off' is not a verdict, it is the absence of one: the gate did
            # not run that day (a non-run weekday, or one called off).
            'outcome': 'off' if row_off else qr_judge.judged_outcome(r),
            'amount_cents': r.get('amount_cents') or 0,
        })
        charged += r.get('amount_cents') or 0
    history = {'from': hist_from, 'to': ymd, 'days': days,
               'charged_cents': charged}

    # THE HOURS LADDER, for a gate whose proof is a number (2026-09-02). Same
    # rule as everything else on this read-out: a JUDGED day is read back off
    # its own row, an open one is resolved live through hours_satisfies — the
    # judge's own predicate, never a second copy of the arithmetic.
    #
    # A judged day deliberately reports no incoming bucket. It is not stored,
    # and it is not recoverable from what is: on a met day bucket_after is
    # exactly logged - required whatever the bucket was, so any figure shown
    # would be a guess. Better a gap than a number the judge never used.
    hours = None
    if qr_judge.is_hours_gate(node):
        if judged and judged.get('req_minutes') is not None:
            hours = {'required_minutes': judged['req_minutes'],
                     'logged_minutes': judged['minutes_logged'],
                     'bucket_after_minutes': judged['bucket_after_minutes'],
                     'bucket_minutes': None, 'frozen': True,
                     'passes': not judged.get('failure_reason')}
        else:
            bucket = storage.qr_bucket_before(node['id'], ymd)
            passes, logged, req, after = qr_judge.hours_satisfies(
                node, ymd, bucket_in=bucket)
            hours = {'required_minutes': req, 'logged_minutes': logged,
                     'bucket_after_minutes': after, 'bucket_minutes': bucket,
                     'frozen': False, 'passes': passes}
        hours['target_minutes'] = qr_judge.target_minutes(node)

    return {
        'node_id': node['id'], 'label': node['label'], 'date': ymd,
        'applies': applies, 'active': bool(node.get('active')),
        # THE DAY OFF, and whether it can still be turned on or off. Both are
        # resolutions the judge owns (applies_on, override_locked) and the
        # read-out renders them — a client deciding for itself whether the 24h
        # lock had bitten would draw a verb the server is about to refuse.
        'skipped': skipped,
        # Off AND not drawn — the calendar neither shows nor is clipped by it.
        'hidden': bool(override and override.get('hidden')),
        'skip_locked': qr_judge.override_locked(node, ymd, now),
        # Whether the window may only move INWARD — the lock, unless the day
        # is called off (_window_moves_freely).
        'window_locked': qr_judge.override_locked(node, ymd, now)
                         and not _window_moves_freely(node['id'], ymd),
        # Inside the lock a day can still be tightened; whether REMOVING its
        # override would be one is the server's answer too.
        'remove_locked': _remove_override_locked(node, ymd, now),
        # The day's own override row, as stored — what an undo of a window
        # drag restores (or DELETEs, when there was none).
        'override': override,
        'proof_mode': node.get('proof_mode') or 'link',
        # THE MINUTES ARE SERVED, not re-derived. The timeline draws the
        # window from this payload, and both ends are a resolution rule the
        # judge owns (the window ladder, the offset). A client that recomputed
        # them would draw a day the judge does not believe in.
        #
        # Minutes run from midnight of THIS date, so past 1440 means tomorrow
        # (a +1d deadline). Same convention as the client's semantic minutes.
        'window': {'start': start, 'end': end, 'offset_days': offset,
                   'close_date': close_date, 'from': source,
                   'start_min': qr_judge._hhmm_min(start),
                   'end_min': qr_judge._hhmm_min(end) + int(offset or 0) * 1440,
                   # ALL DAY: the window is where the pill sits and nothing
                   # else. Said here rather than worked out client-side,
                   # because "does this time judge me" is the first question
                   # the read-out has to answer honestly — and `closed` is
                   # then the moment the DAY stops moving (settle_after), not
                   # the moment a decorative window ends.
                   'all_day': all_day,
                   'closed': now >= qr_judge.settle_after(
                       node, ymd, (start, end, offset))},
        'history': history,
        'location': loc,
        # A TAG GATE IS CLEARED BY A TAG, not by standing at the pin
        # (scan_refusal ignores the fence there), so its read-out names the
        # tags that clear THIS day instead of the geofence — which read as
        # "be at Kanji Hall" on a Tuesday that wanted the gym tag.
        'clears_with': (qr_judge.tags_clearing(node, ymd)
                        if (node.get('proof_mode') or 'link') == 'tag' else None),
        'scans': scans,
        'hours': hours,
        'judged': judged,
        # ONE PROOF, ONE VERDICT (2026-09-02). This replaces the two named
        # halves the 50/50 split served. `proof` says which question was asked,
        # so the read-out states the day in the gate's own terms rather than
        # showing a scan row on a gate that has never had a scan.
        'verdict': {
            'passed': bool(passed),
            'reason': verdict_reason,
            'owed_cents': 0 if (passed or off) else stake,
            'off': off,
            'proof': node.get('proof_mode') or 'link',
            'met': any(sc['satisfies'] for sc in in_window),
            'settles_at': qr_judge.settle_after(
                node, ymd, (start, end, offset)).strftime('%Y-%m-%d %H:%M'),
        },
        'stake_cents': stake,
        'live': settings['live'],
        # THE COMMITMENT for this day, if the judge has written one: sealed
        # (the window opened and this is what is judged) or provisional (what
        # it will seal if nothing changes). None means the day cannot cost
        # anything. staked_cents None is a day judged for the record only.
        'commitment': _commitment_payload(node['id'], ymd),
        'tags': _tag_payloads(node['id']),
        'pending_changes': storage.qr_get_pending_changes(node['id']),
    }


def _commitment_payload(node_id, ymd):
    c = storage.qr_get_commitment(node_id, ymd)
    if not c:
        return None
    return {'sealed': bool(c['sealed_at']), 'sealed_at': c['sealed_at'],
            'staked_cents': c['staked_cents'], 'window_start': c['window_start'],
            'window_end': c['window_end'], 'offset_days': c['offset_days'] or 0}


def _scan_local_hhmm(iso, fmt='%H:%M'):
    # UTC with a trailing Z into the wall clock the window is written in. The
    # process timezone is the app's one lever (_apply_timezone), so
    # fromtimestamp follows it with no zone threaded through.
    try:
        dt = datetime.strptime(iso[:19], '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None
    return datetime.fromtimestamp(
        dt.replace(tzinfo=timezone.utc).timestamp()).strftime(fmt)


def _schedule_label(node):
    if not node.get('source_uid'):
        return ''
    resolve, _ = storage.schedule_resolver()
    src = resolve(node['source_uid'])
    if not src:
        return ''
    try:
        return schedule.describe(src, resolve)
    except schedule.Cycle:
        return 'broken: this schedule refers to itself'


@app.route('/api/accountability/nodes/<int:id>/day', methods=['GET'])
def accountability_node_day(id):
    ymd = request.args.get('date') or date_cls.today().isoformat()
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    node = next((n for n in storage.qr_get_nodes() if n['id'] == id), None)
    if not node:
        return jsonify({'error': 'no such gate'}), 404
    return jsonify(_gate_day_payload(node, ymd))


# (Named for the planned-hours spans it was written for, removed 2026-10-10;
# a one-date block's bounds are the same question and still ask it.)
def _plan_span_bounds(data):
    # MINUTES, and the same convention the timeline draws in: from midnight of
    # the span's own date, so an end past 1440 is a span running into tomorrow.
    # Never HH:MM — those only order correctly inside one day.
    try:
        start = int(data.get('start_min'))
        end = int(data.get('end_min'))
    except (TypeError, ValueError):
        return None, (jsonify({'error': 'start_min and end_min must be whole minutes'}), 400)
    if start < 0 or end > 2880 or end - start < 5:
        return None, (jsonify({'error': 'a span runs at least 5 minutes, inside two days'}), 400)
    return (start, end), None


# THE HOURS GATE (2026-09-02). Two routes, not one with two methods, and the
# split is the point: the READ may default to today, the WRITE may not. This
# gate's day runs to 04:00 the next morning, so for four hours every night the
# clock and the day disagree — and that is exactly when the number gets typed.
# A read of the wrong day shows you something; a write to the wrong day charges
# you for one.
def _hours_node(id):
    node = next((n for n in storage.qr_get_nodes() if n['id'] == id), None)
    if not node:
        return None, (jsonify({'error': 'no such gate'}), 404)
    if not qr_judge.is_hours_gate(node):
        return None, (jsonify({'error': 'not an hours gate'}), 400)
    return node, None


@app.route('/api/accountability/nodes/<int:id>/hours', methods=['GET'])
def accountability_node_hours(id):
    # Serves the day RESOLVED — target, bucket, requirement, what has been
    # logged and whether that passes — so the client renders an answer it never
    # computes.
    node, err = _hours_node(id)
    if err:
        return err
    ymd = request.args.get('date') or date_cls.today().isoformat()
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    return jsonify(_hours_day_payload(node, ymd))


@app.route('/api/accountability/nodes/<int:id>/hours', methods=['PUT'])
def put_accountability_node_hours(id):
    # The day comes from the surface that knows it (flowRunView.date in the
    # runner). There is no default here on purpose — see the note above.
    node, err = _hours_node(id)
    if err:
        return err
    data = request.get_json(force=True) or {}
    ymd = (data.get('date') or '').strip()
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    try:
        minutes = int(data.get('minutes'))
    except (TypeError, ValueError):
        return jsonify({'error': 'minutes must be a whole number'}), 400
    if minutes < 0 or minutes > 1440:
        return jsonify({'error': 'minutes must be between 0 and 1440'}), 400
    # A judged day is FROZEN, and this is the door that could otherwise walk
    # around that: a stale tab filing tonight's minutes under a day already
    # charged. The window close is the deadline, and it is the whole
    # accountability — refused here, not merely hidden in the UI.
    if storage.qr_judgment_exists(id, ymd):
        return jsonify({'error': 'that day is already judged'}), 409
    start, end, offset = qr_judge.resolve_window(node, ymd)
    # The judge's own resolution and the judge's own clock helper: a route that
    # worked out its own close would be a second answer to "when does this day
    # end", which is the one thing that must not disagree here.
    close = qr_judge._local_dt(qr_judge.close_date_of(ymd, offset), end)
    if datetime.now() > close:
        return jsonify({'error': 'that day closed at ' + close.strftime('%Y-%m-%d %H:%M'),
                        'closed': True}), 409
    storage.put_study_entry(id, ymd, minutes)
    return jsonify(_hours_day_payload(node, ymd))


def _hours_day_payload(node, ymd):
    bucket = storage.qr_bucket_before(node['id'], ymd)
    passed, logged, req, after = qr_judge.hours_satisfies(node, ymd, bucket_in=bucket)
    return {'date': ymd, 'node_id': node['id'],
            'target_minutes': qr_judge.target_minutes(node),
            'bucket_minutes': bucket,
            'required_minutes': req, 'logged_minutes': logged,
            'passes': passed, 'bucket_after_minutes': after,
            'judged': bool(storage.qr_judgment_exists(node['id'], ymd))}


# EVERY GATE'S DAY IN ONE READ, for the dashboard's day view. The same payload
# the per-gate read-out serves, per node — composed here, never a second
# resolution of it.
@app.route('/api/gates/day', methods=['GET'])
def gates_day():
    ymd = request.args.get('date') or date_cls.today().isoformat()
    if not _YMD_RE.match(ymd):
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    storage.qr_apply_due_pending_changes(datetime.now().isoformat())
    now = datetime.now()
    with storage.read_scope():
        return jsonify({'date': ymd,
                        'gates': [_gate_day_payload(n, ymd, now) for n in storage.qr_get_nodes()]})


# A range of /api/gates/day in one request, keyed by date (the calendar's
# week): the pending changes applied and the gates read once, not per day.
@app.route('/api/gates/days', methods=['GET'])
def gates_days():
    dates = _date_range(request.args.get('from'), request.args.get('to'))
    if dates is None:
        return jsonify({'error': 'from and to are YYYY-MM-DD, in order'}), 400
    storage.qr_apply_due_pending_changes(datetime.now().isoformat())
    now = datetime.now()
    with storage.read_scope():
        nodes = storage.qr_get_nodes()
        # A `!` line in a day's plan is a gate too (qr_judge, PHOTO GATES).
        return jsonify({d: {'date': d, 'gates': [_gate_day_payload(n, d, now) for n in nodes],
                            'plan_gates': qr_judge.plan_gates_read(d)}
                        for d in dates})


# THE LEDGER: every judged row for every gate — met, missed, called off, and
# what each one cost — read back off the frozen rows, never re-scored.
@app.route('/api/gates/ledger', methods=['GET'])
def gates_ledger():
    to_date = request.args.get('to') or date_cls.today().isoformat()
    from_date = request.args.get('from') or (date_cls.fromisoformat(to_date)
                                             - timedelta(days=29)).isoformat()
    if not (_YMD_RE.match(from_date) and _YMD_RE.match(to_date)) or from_date > to_date:
        return jsonify({'error': 'from and to must be YYYY-MM-DD, in order'}), 400
    labels = {n['id']: n['label'] for n in storage.qr_get_nodes()}
    rows = []
    for r in storage.qr_ledger_between(from_date, to_date):
        off = (r.get('charge_status') or '') == 'n/a'
        rows.append(dict(r, label=labels.get(r['node_id'], f'gate {r["node_id"]} (deleted)'),
                         outcome='off' if off else qr_judge.judged_outcome(r)))
    return jsonify({'from': from_date, 'to': to_date, 'rows': rows})


@app.route('/api/accountability/outcomes', methods=['GET'])
def accountability_outcomes():
    from_date = request.args.get('from', '')
    to_date = request.args.get('to', '')
    if not (_YMD_RE.match(from_date) and _YMD_RE.match(to_date)) or from_date > to_date:
        return jsonify({'error': 'from and to required (YYYY-MM-DD)'}), 400
    with storage.read_scope():
        return jsonify(qr_judge.outcomes(from_date, to_date))


@app.route('/api/accountability/nodes/<int:id>', methods=['PATCH', 'DELETE'])
def patch_accountability_node(id):
    nodes = {n['id']: n for n in storage.qr_get_nodes()}
    node = nodes.get(id)
    if not node:
        return jsonify({'error': 'unknown node'}), 404

    # silent: a DELETE arrives with no body at all, and asking for JSON that
    # is not there is a 415 rather than an empty dict.
    data = request.get_json(silent=True) or {}
    # WHEN a change starts, asked once and answered in one place. A blank or
    # absent date means the old behaviour exactly: tightenings now, easings in
    # 24h. A date is a floor, never a bypass — qr_judge.schedule_node_patch
    # takes the later of the two.
    effective_from = (data.pop('effective_from', None) or
                      request.args.get('effective_from') or None)
    if effective_from and not _YMD_RE.match(effective_from):
        return jsonify({'error': 'effective_from must be YYYY-MM-DD'}), 400

    if request.method == 'DELETE':
        # An inactive gate is already off the hook, so it goes at once. A LIVE
        # one is deleted on the 24h road, exactly like disabling it: deleting
        # is the loosest change there is, and an instant delete would be the
        # escape hatch the whole system exists to close. Queued, not refused —
        # "deactivate first" was a dead end that read as a bug (2026-08-15).
        if not node['active'] and not effective_from:
            storage.qr_delete_node(id)
            return jsonify({'ok': True})
        at, effective = _gate_landing(effective_from, eases=True)
        storage.qr_cancel_pending_change(id, storage.QR_DELETE_FIELD)
        storage.qr_add_pending_change(id, storage.QR_DELETE_FIELD, '1', at, effective)
        return jsonify({'pending': True, 'apply_at': at, 'effective_date': effective})

    if str(data.get('proof_mode') or '') == 'routine':
        # ROUTINE GATES ARE GONE (2026-10-05, Quentin's instruction: routines
        # are plain lists now, and nothing runs them). A row that still says
        # 'routine' never runs (qr_judge.applies_on), so accepting the mode
        # would make a gate that is silently off.
        return jsonify({'error': 'routine gates are gone'}), 400

    if str(data.get('proof_mode') or '') == 'tag' and node.get('proof_mode') != 'tag':
        # A gate nothing can clear is not a commitment, it is a charge every
        # day — so this is refused at the door instead of applied as the
        # tightening it technically is. (Refused IN WORDS, and the client
        # toasts it: the sheet's foot is where the keyboard sits.)
        live = [t for t in storage.qr_tags_for_node(id, active_only=True)
                if t['uid'].upper() in ntag.load_keys()]
        if not live:
            return jsonify({'error': 'add a tag with its keys first — a tag-only gate '
                                     'with no live tag could never be cleared'}), 400
        bare = qr_judge.uncovered_days(dict(node, proof_mode='tag'),
                                       storage.qr_tags_for_node(id),
                                       {u.upper() for u in ntag.load_keys()})
        if bare:
            return jsonify({'error': 'no live tag clears it on ' + qr_judge.day_names(bare)
                                     + ' — give a tag those days first'}), 400
    immediate, pending = qr_judge.schedule_node_patch(node, data, effective_from)
    if immediate:
        storage.qr_update_node(id, immediate)
        # Newest intent wins in BOTH directions: a field tightened now must drop
        # any deferred loosening still queued for it, or that older change would
        # land 24h later and quietly undo the tightening.
        for field in immediate:
            storage.qr_cancel_pending_change(id, field)
    for field, p in pending.items():
        storage.qr_cancel_pending_change(id, field)   # newest intent wins
        storage.qr_add_pending_change(id, field, p['value'], p['apply_at'],
                                      p['effective_date'])
    return jsonify({'immediate': list(immediate), 'pending': list(pending),
                    'scheduled': {f: {'apply_at': p['apply_at'],
                                      'effective_date': p['effective_date']}
                                  for f, p in pending.items()},
                    # Kept for the surfaces built around one timestamp: the
                    # LAST day anything in this patch starts, which is the day
                    # the whole change is really in force.
                    'apply_at': (max(p['apply_at'] for p in pending.values())
                                 if pending else None),
                    'effective_date': (max(p['effective_date'] for p in pending.values())
                                       if pending else None)})


# The same two floors as schedule_node_patch, for the routes that already know
# which way their change goes (a pause and a delete only ever ease).
def _gate_landing(effective_from, eases=True, now=None):
    now = now or datetime.now()
    at = now + timedelta(hours=qr_judge.LOOSEN_DELAY_H) if eases else now
    if effective_from:
        want = datetime.combine(date_cls.fromisoformat(effective_from),
                                datetime.min.time())
        if want > at:
            at = want
    return at.isoformat(), storage.effective_date_for(at)


@app.route('/api/accountability/nodes/<int:id>/disable', methods=['PATCH'])
def disable_accountability_node(id):
    data = request.get_json(silent=True) or {}
    effective_from = data.get('effective_from') or None
    if effective_from and not _YMD_RE.match(effective_from):
        return jsonify({'error': 'effective_from must be YYYY-MM-DD'}), 400
    at, effective = _gate_landing(effective_from, eases=True)
    storage.qr_cancel_pending_change(id, 'active')
    storage.qr_add_pending_change(id, 'active', '0', at, effective)
    return jsonify({'pending': True, 'apply_at': at, 'effective_date': effective})


# Calling a queued change off. Nothing was applied, so there is nothing to put
# back — cancelling is the gate staying exactly as it is, which is the tighter
# direction and therefore always immediate.
@app.route('/api/accountability/nodes/<int:id>/pending/<field>', methods=['DELETE'])
def cancel_accountability_pending(id, field):
    storage.qr_cancel_pending_change(id, field)
    return jsonify(storage.qr_get_pending_changes(id))


@app.route('/api/accountability/nodes/<int:id>/activate', methods=['PATCH'])
def activate_accountability_node(id):
    # Cancels a PENDING disable, and turns an already-PAUSED gate back on at
    # once. It used to do only the first, on the reasoning that resuming would
    # let you park a commitment past an awkward day — but the pause already
    # waited its 24h, and resuming is a tightening, which is_loosening says
    # applies immediately. The sheet toasted "active" while the gate stayed
    # paused, which read as a save that did not take (2026-09-30, Quentin's
    # report). A queued DELETION is called off too: keeping the gate is the
    # same intent.
    node = next((n for n in storage.qr_get_nodes() if n['id'] == id), None)
    if not node:
        return jsonify({'error': 'unknown node'}), 404
    storage.qr_cancel_pending_change(id, 'active')
    storage.qr_cancel_pending_change(id, storage.QR_DELETE_FIELD)
    if not node['active']:
        immediate, _ = qr_judge.schedule_node_patch(node, {'active': 1})
        if immediate:
            storage.qr_update_node(id, immediate)
    return jsonify({'ok': True})


@app.route('/api/locations', methods=['GET', 'POST'])
def locations():
    if request.method == 'POST':
        data = request.get_json()
        result = storage.create_location(
            data['name'], data['lat'], data['lng'], data.get('radius_m') or 150,
            active=0 if data.get('active') == 0 else 1)
        return jsonify(result), 201
    return jsonify(storage.get_locations())


# ARRIVAL — the cue the app could never give itself.
#
# The phone knows one thing this server cannot: that you just walked in. It
# sends that and nothing else; the message is composed HERE, from live data, at
# the moment it is sent. That is the whole reason this design has no ledger and
# no reconcile — nothing is ever copied onto the device, so nothing on the
# device can go stale, and a notification cannot name an errand already done.
#
# Deliberately NOT a write: an arrival changes no row. It reads, and it may
# send. Nothing about the day is recorded, which is also why no location
# history accumulates — see the design doc; storing the stream was rejected.
#
# Sent once per (place, day) unless the item set CHANGES. The memo is in
# memory, not a table: losing it on restart costs one duplicate notification,
# which is not worth a migration or a daybook classification.
_arrival_sent = {}


def _resolve_arrival(data):
    # Three ways in, because the phone app decides which it can offer.
    # OwnTracks sends a region transition whose `desc` is the waypoint name,
    # so name-matching is the path that needs no ids on the device.
    locs = storage.get_locations()
    if data.get('location_id') is not None:
        return next((l for l in locs if l['id'] == data['location_id']), None)
    name = (data.get('desc') or data.get('name') or '').strip().lower()
    if name:
        return next((l for l in locs if (l['name'] or '').strip().lower() == name), None)
    try:
        lat, lng = float(data['lat']), float(data.get('lon', data.get('lng')))
    except (KeyError, TypeError, ValueError):
        return None
    # Nearest whose radius actually contains the fix — never merely nearest,
    # which would fire at a place you drove past.
    best = None
    for l in locs:
        d = _haversine_m(lat, lng, l['lat'], l['lng'])
        if d <= (l['radius_m'] or 150) and (best is None or d < best[0]):
            best = (d, l)
    return best[1] if best else None


def _haversine_m(a_lat, a_lng, b_lat, b_lng):
    import math
    R = 6371000.0
    dlat = math.radians(b_lat - a_lat)
    dlng = math.radians(b_lng - a_lng)
    h = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(a_lat)) * math.cos(math.radians(b_lat)) * math.sin(dlng / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


# A notification to the phone, as Settings -> Connections says to send it. False
# is a dry run (not live); a failed send raises.
def _push(title, message):
    if not (config.get('notify_live') or '').strip():
        return False
    aggregator.notify(
        config.get('notify_kind', 'ntfy'), config.get('notify_url', ''), message,
        title=title, token=config.get('notify_token'), user=config.get('notify_user'))
    return True


@app.route('/api/arrival', methods=['POST'])
def post_arrival():
    data = request.get_json(silent=True) or {}

    # EVERY CONTACT LEAVES A MARK, whatever happens to it. `arrival_last` is
    # only written once a place has RESOLVED, so a rejected token and a phone
    # that never called look identical from Settings — which is exactly the
    # question being asked while setting the phone up. This answers it:
    #   (nothing)  the phone has never reached this server
    #   REJECTED   it is calling, and the token is wrong
    #   ping       it is calling and authenticated — the URL works — but has
    #              not crossed a region yet
    #   leave      it is sending transitions; you left rather than arrived
    # Never records the token, only the shape of what arrived.
    def seen(note):
        storage.set_setting('arrival_last_seen',
                            f'{datetime.now().isoformat(timespec="seconds")} {note}')

    want = (config.get('arrival_token') or '').strip()
    if not want:
        seen('REJECTED - arrival_token is not set on the server')
        return jsonify({'error': 'arrival_token is not set'}), 503
    # THREE PLACES, because the caller does not control all of them.
    # OwnTracks' URL field is documented as http[s]://[user[:password]@]host,
    # so the token can ride as the Basic-auth PASSWORD — and that is the form
    # to prefer: Werkzeug logs the request line, so a token in the query string
    # ends up in the access log, while an Authorization header does not. The
    # query string still works, for curl and for anything that cannot do Basic.
    auth = request.authorization
    sent = (data.get('token') or request.args.get('token')
            or (auth.password if auth and auth.password else '') or '').strip()
    if sent != want:
        seen('REJECTED - bad token' + ('' if sent else ' (none sent)'))
        return jsonify({'error': 'bad token'}), 403
    # ONLY A TRANSITION IS AN ARRIVAL. OwnTracks HTTP mode posts EVERY location
    # update to this one URL — `_type: location` pings, several a minute while
    # moving — and those carry a lat/lon that would resolve to whatever region
    # you are standing in. Without this guard the fix that told us you arrived
    # would keep telling us, and the dedup memo would be the only thing between
    # you and a notification per ping. A payload that names its type must say
    # `transition`; one that names none is a hand-made call and is trusted.
    kind = (data.get('_type') or '').strip().lower()
    if kind and kind != 'transition':
        seen(f'ping ({kind}) - authenticated, no region crossed yet')
        return '', 204
    # A geofence app sends enter AND leave. Only arriving is a cue; leaving is
    # accepted so the phone need not be taught to withhold it.
    event = (data.get('event') or 'enter').strip().lower()
    if event != 'enter':
        seen(f'{event} {data.get("desc") or ""}'.strip())
        return '', 204
    seen(f'enter {data.get("desc") or "(by coordinates)"}')
    loc = _resolve_arrival(data)
    if not loc:
        storage.set_setting('arrival_last', f'{datetime.now().isoformat(timespec="seconds")} '
                                            f'unknown place')
        return jsonify({'error': 'no matching location'}), 404
    today = date_cls.today().isoformat()
    items = storage.items_at_location(loc['id'], today)
    storage.set_setting('arrival_last',
                        f'{datetime.now().isoformat(timespec="seconds")} '
                        f'{loc["name"]} — {len(items)} live')
    if not items:
        return '', 204                      # arriving with nothing to do is silent
    key = (loc['id'], today)
    stamp = tuple(sorted(i['id'] for i in items))
    if _arrival_sent.get(key) == stamp:
        return '', 204                      # same place, same day, same items
    _arrival_sent[key] = stamp

    lines = [i['content'] for i in items[:5]]
    if len(items) > 5:
        lines.append(f'+{len(items) - 5} more')
    message = '\n'.join(lines)
    if not (config.get('notify_live') or '').strip():
        storage.set_setting('arrival_last_send',
                            f'{datetime.now().isoformat(timespec="seconds")} DRY RUN '
                            f'{loc["name"]}: {len(items)} item(s)')
        return jsonify({'dry_run': True, 'location': loc['name'], 'items': len(items),
                        'message': message}), 200
    try:
        _push(loc['name'], message)
        storage.set_setting('arrival_last_send',
                            f'{datetime.now().isoformat(timespec="seconds")} sent '
                            f'{loc["name"]}: {len(items)} item(s)')
    except Exception as e:
        # LOUD. Silence is what success looks like here too, so a swallowed
        # failure is indistinguishable from a quiet day.
        _arrival_sent.pop(key, None)         # let the next arrival retry
        storage.set_setting('arrival_last_send',
                            f'{datetime.now().isoformat(timespec="seconds")} FAILED '
                            f'{loc["name"]}: {e}')
        print(f'arrival: send failed for {loc["name"]}: {e}')
        return jsonify({'error': f'send failed: {e}'}), 502
    return '', 204


# THE REGIONS, SERVED. This is what stops the phone being hand-wired: adding a
# location in Settings makes it live everywhere, instead of one geofence typed
# into the device per place.
#
# OwnTracks' waypoint shape. `tst` is the waypoint's IDENTITY on import — reuse
# it and the app updates that region, change it and you get a duplicate — so it
# has to be stable per location and cannot be "now". The location id is the
# stable identity we have, offset into plausible-timestamp range; nothing reads
# the date back, only the sameness.
#
# PAUSED LOCATIONS ARE INCLUDED, deliberately. "Just this once" pauses a place
# so the pickers stop offering it, never so its geofence stops working — that
# distinction is the whole point of a one-off address, and dropping them here
# would silently break exactly the errands this feature exists for.
WAYPOINT_TST_BASE = 1750000000


@app.route('/api/locations/waypoints')
def get_location_waypoints():
    want = (config.get('arrival_token') or '').strip()
    if not want:
        return jsonify({'error': 'arrival_token is not set'}), 503
    auth = request.authorization
    sent = ((request.args.get('token') or '')
            or (auth.password if auth and auth.password else '')).strip()
    if sent != want:
        # These are home addresses. Same secret as the arrivals they enable.
        return jsonify({'error': 'bad token'}), 403
    return jsonify({
        '_type': 'waypoints',
        'waypoints': [{
            '_type': 'waypoint',
            'desc': l['name'],
            'lat': l['lat'],
            'lon': l['lng'],
            'rad': l['radius_m'] or 150,
            'tst': WAYPOINT_TST_BASE + l['id'],
        } for l in storage.get_locations()],
    })


# ONE TAP INSTEAD OF A MENU HUNT. OwnTracks' own iOS setup docs are unwritten
# ("FIXME: configure the iOS app"), and its settings live behind an unlabelled
# icon — so configuring it by hand means guessing at an interface. A .otrc
# config file sidesteps all of it: open this URL on the phone and iOS offers to
# hand the file to OwnTracks, which imports the mode, the endpoint and every
# region in one go.
#
# mode 3 is HTTP (0 is MQTT) — from OwnTracks' JSON reference, not guessed.
#
# The URL is built from the request's OWN host, so whatever address the phone
# reached this on is the address it will post back to. Hard-coding a tailnet IP
# here would break the moment it is opened from anywhere else.
#
# The token is embedded as the Basic-auth password, which is both what keeps it
# out of the access log and what makes this file a SECRET: it is the whole
# credential. Served as an attachment so Safari treats it as a file to open
# rather than text to display.
OWNTRACKS_MODE_HTTP = 3


def _owntracks_config(token, req):
    # ONE builder for both delivery routes, so the file you download and the
    # link you tap can never describe different endpoints.
    scheme = req.headers.get('X-Forwarded-Proto') or req.scheme
    return {
        '_type': 'configuration',
        'mode': OWNTRACKS_MODE_HTTP,
        'url': f'{scheme}://qpa:{token}@{req.host}/api/arrival',
        'waypoints': [{
            '_type': 'waypoint',
            'desc': l['name'],
            'lat': l['lat'],
            'lon': l['lng'],
            'rad': l['radius_m'] or 150,
            'tst': WAYPOINT_TST_BASE + l['id'],
        } for l in storage.get_locations()],
    }


@app.route('/api/owntracks/config')
def get_owntracks_config():
    want = (config.get('arrival_token') or '').strip()
    if not want:
        return jsonify({'error': 'arrival_token is not set'}), 503
    auth = request.authorization
    sent = ((request.args.get('token') or '')
            or (auth.password if auth and auth.password else '')).strip()
    if sent != want:
        return jsonify({'error': 'bad token'}), 403
    payload = _owntracks_config(want, request)
    return app.response_class(
        json.dumps(payload, indent=2),
        mimetype='application/json',
        headers={'Content-Disposition': 'attachment; filename="owntracks.otrc"'})


# THE SAME CONFIG, HANDED STRAIGHT TO THE APP. The .otrc download above relies
# on Safari saving a file and iOS offering to open it with OwnTracks, and that
# hand-off failed in practice ("URI or file config not found"). OwnTracks
# documents exactly one alternative — owntracks:///config?inline=<base64> — and
# no remote-fetch parameter, so the config has to travel INSIDE the link.
#
# A 302 to that scheme is what makes it one tap: Safari follows the redirect
# and iOS hands the payload to the app. No file, no Files.app, no menu.
#
# This is a REDIRECT, not a page — the JSON-only rule is untouched.
@app.route('/api/owntracks/install')
def get_owntracks_install():
    want = (config.get('arrival_token') or '').strip()
    if not want:
        return jsonify({'error': 'arrival_token is not set'}), 503
    if (request.args.get('token') or '').strip() != want:
        return jsonify({'error': 'bad token'}), 403
    blob = json.dumps(_owntracks_config(want, request)).encode('utf-8')
    b64 = base64.b64encode(blob).decode('ascii')
    # Percent-encoded: raw base64 contains + and =, and a + in a query string
    # decodes as a SPACE, which would corrupt the payload for some fraction of
    # configs and look like a mystery parse failure.
    # The Location header is set BY HAND. flask.redirect() runs the target
    # through Werkzeug's URL normaliser, which rewrites owntracks:///config to
    # owntracks:/config — three slashes to one. OwnTracks documents the triple
    # form, and a scheme handler that does not match is exactly how this
    # surfaces: "URI or file config not found".
    target = 'owntracks:///config?inline=' + urllib.parse.quote(b64, safe='')
    resp = app.response_class(status=302)
    resp.headers['Location'] = target
    return resp


@app.route('/api/locations/<int:id>/items')
def get_location_items(id):
    # What is live AT a place. Read-only, and the answer an arrival will be
    # composed from — so the notification never restates a copy held anywhere
    # else, it asks this.
    return jsonify(storage.items_at_location(id, request.args.get('date')))


# ADDRESS IN, COORDINATES OUT. Typing a latitude by hand is the friction that
# kept one-off places out of the system entirely, so the geocoder exists to
# make creating a location cost one search instead of a map lookup.
#
# READ-ONLY: it returns candidates and writes nothing. Picking one is a
# separate POST, because deciding a place exists is a decision.
@app.route('/api/geocode')
def get_geocode():
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify([])
    try:
        return jsonify(aggregator.geocode(q, config.get('geocode_user_agent', '')))
    except ValueError as e:
        # Not set up yet — a 400 the UI can SAY, rather than an empty list that
        # would read as "no such address".
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'lookup failed: {e}'}), 502


# --- Schedules: the one occurrence source (schedule.py) ------
#
# One collection for all three constructors — the picker decides which by what
# was answered, so the route never asks. `?date=` adds each source's wall-clock
# intervals for that day, which is the half the client can evaluate itself.

_SOURCE_FIELDS = ('title', 'start', 'duration', 'recurrenceRules',
                  'overrides', 'entries', 'follows', 'ends')


def _with_label(row):
    if not row:
        return row
    resolve, _ = storage.schedule_resolver()
    try:
        row['label'] = schedule.describe(resolve(row['uid']), resolve)
    except schedule.Cycle:
        row['label'] = 'broken: this schedule refers to itself'
    return row


@app.route('/api/schedules')
def get_schedules_route():
    return jsonify(storage.get_schedule_sources(
        request.args.get('date'),
        include_unnamed=request.args.get('unnamed') == '1'))


@app.route('/api/schedules', methods=['POST'])
def post_schedule():
    data = request.get_json()
    kind = data.get('kind')
    if kind not in schedule.KINDS:
        return jsonify({'error': 'kind must be rule, schedule or derived'}), 400
    fields = {k: data[k] for k in _SOURCE_FIELDS if k in data}
    try:
        return jsonify(_with_label(storage.create_schedule_source(kind, **fields))), 201
    except schedule.Cycle as e:
        return jsonify({'error': f'that would make {e} contain itself'}), 400


@app.route('/api/schedules/<uid>', methods=['PATCH'])
def patch_schedule(uid):
    data = request.get_json()
    fields = {k: data[k] for k in _SOURCE_FIELDS if k in data}
    if data.get('kind') in schedule.KINDS:
        fields['kind'] = data['kind']
    try:
        row = storage.update_schedule_source(uid, **fields)
    except schedule.Cycle as e:
        return jsonify({'error': f'that would make {e} contain itself'}), 400
    return jsonify(_with_label(row)) if row else ('', 404)


@app.route('/api/schedules/<uid>', methods=['DELETE'])
def delete_schedule(uid):
    # Always allowed: every holder keeps an unnamed copy of the hours, so this
    # un-shares rather than removes. See storage.delete_schedule_source.
    storage.delete_schedule_source(uid)
    return '', 204


# --- Context bindings: tag→time, tag→device -----------------

@app.route('/api/tag-times')
def get_tag_times_route():
    return jsonify(storage.get_tag_times())


@app.route('/api/tag-times', methods=['POST'])
def post_tag_time():
    data = request.get_json()
    tag = (data.get('tag') or '').strip().lower()
    if not tag or not data.get('source_uid'):
        return jsonify({'error': 'tag and source_uid are required'}), 400
    storage.set_tag_time(tag, data['source_uid'])
    return jsonify(storage.get_tag_times()), 201


@app.route('/api/tag-times/<tag>', methods=['DELETE'])
def delete_tag_time_route(tag):
    storage.delete_tag_time(tag)
    return '', 204


# Which tags get asked about each morning, and today's answers. One GET so the
# client needs a single round trip for both halves of the gate.
@app.route('/api/tag-daily')
def get_tag_daily_route():
    date = request.args.get('date') or date_cls.today().isoformat()
    # `tags` is every tag that is ASKED about — the context picker's own list,
    # and what the toggle in it writes. `live` is the subset any available item
    # actually carries: the morning step asks that, because a question about a
    # tag nothing is waiting on cannot change what the pool shows. Resolved
    # here, not narrowed in app.js, so the step and the picker cannot end up
    # with two ideas of what is being asked.
    return jsonify({'tags': storage.get_tag_daily(),
                    'live': storage.tag_daily_live(),
                    'answers': storage.get_tag_day(date)})


@app.route('/api/tag-daily', methods=['POST'])
def post_tag_daily():
    data = request.get_json() or {}
    tag = (data.get('tag') or '').strip().lower()
    if not tag:
        return jsonify({'error': 'tag is required'}), 400
    storage.set_tag_daily(tag, bool(data.get('on', True)))
    return jsonify({'tags': storage.get_tag_daily(),
                    'live': storage.tag_daily_live()}), 201


@app.route('/api/tag-daily/answer', methods=['POST'])
def post_tag_day():
    data = request.get_json() or {}
    tag = (data.get('tag') or '').strip().lower()
    if not tag:
        return jsonify({'error': 'tag is required'}), 400
    date = data.get('date') or date_cls.today().isoformat()
    # applies=null CLEARS the answer, which is what an undo replays — back to
    # unanswered, which excludes nothing.
    return jsonify(storage.set_tag_day(tag, date, data.get('applies')))


@app.route('/api/tag-devices')
def get_tag_devices_route():
    return jsonify(storage.get_tag_devices())


@app.route('/api/tag-devices', methods=['POST'])
def post_tag_device():
    data = request.get_json()
    tag = (data.get('tag') or '').strip().lower()
    device = (data.get('device') or '').strip().lower()
    if not tag or device not in ('pc', 'phone'):
        return jsonify({'error': 'tag and device (pc|phone) are required'}), 400
    storage.set_tag_device(tag, device)
    return jsonify(storage.get_tag_devices()), 201


@app.route('/api/tag-devices/<tag>', methods=['DELETE'])
def delete_tag_device_route(tag):
    storage.delete_tag_device(tag)
    return '', 204


@app.route('/api/tag-locations')
def get_tag_locations_route():
    return jsonify(storage.get_tag_locations())


@app.route('/api/tag-locations', methods=['POST'])
def post_tag_location():
    data = request.get_json()
    tag = (data.get('tag') or '').strip().lower()
    if not tag or not data.get('location_id'):
        return jsonify({'error': 'tag and location_id are required'}), 400
    storage.set_tag_location(tag, data['location_id'])
    return jsonify(storage.get_tag_locations()), 201


@app.route('/api/tag-locations/<tag>', methods=['DELETE'])
def delete_tag_location_route(tag):
    storage.delete_tag_location(tag)
    return '', 204


@app.route('/api/locations/<int:id>', methods=['PATCH'])
def patch_location(id):
    # Rename and pause, the same two verbs every other settings item has. The
    # coordinates are deliberately not patchable — see storage.update_location.
    data = request.get_json() or {}
    name = None
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'name is required'}), 400
    active = data.get('active') if 'active' in data else None
    if name is None and active is None:
        return jsonify({'error': 'name or active is required'}), 400
    row = storage.update_location(id, name, active)
    if row is None:
        return jsonify({'error': 'unknown location'}), 404
    return jsonify(row)


@app.route('/api/locations/<int:id>', methods=['DELETE'])
def delete_location(id):
    storage.delete_location(id)
    return jsonify({'ok': True})


# ── Tags: the registry, and each gate's assignments ────────
#
# A TAG IS ITS OWN CONFIGURATION (2026-11-12, Quentin's instruction): it is set
# up once in the registry — name, UID, keys — and ASSIGNED to the days of a
# gate's schedule. A gate may have several (2026-08-19) and one tag may be on
# several gates (2026-10-22); each assignment obeys its own gate's rules, in
# the same store the gate's own fields use: a tag going LIVE on a tag-only gate
# is a new way to clear it, so it waits 24h; pausing or removing one is
# tightening and lands at once, unless a running day would be left bare.
def _tag_uid(raw):
    return re.sub(r'[^0-9A-Fa-f]', '', str(raw or '')).upper()


def _nfc_payload(t, keys=None, every=None):
    keys = ntag.load_keys() if keys is None else keys
    every = storage.qr_all_tags() if every is None else every
    return dict(t, keys_set=t['uid'].upper() in keys,
                gates=[{'id': r['id'], 'node_id': r['node_id'], 'node_label': r['node_label'],
                        'days_of_week': r['days_of_week'], 'active': r['active']}
                       for r in every if r['tag_id'] == t['id']])


@app.route('/api/nfc-tags', methods=['GET', 'POST'])
def nfc_tags_route():
    if request.method == 'GET':
        keys, every = ntag.load_keys(), storage.qr_all_tags()
        return jsonify([_nfc_payload(t, keys, every) for t in storage.nfc_tags()])
    d = request.get_json() or {}
    uid = _tag_uid(d.get('uid'))
    if len(uid) != 14:
        return jsonify({'error': 'the UID is 7 bytes — 14 hex characters'}), 400
    label = (d.get('label') or '').strip() or ('Tag ' + uid[-4:])
    tag = storage.nfc_add_tag(label, uid)
    if not tag:
        return jsonify({'error': 'a tag with that UID is already set up'}), 409
    return jsonify(_nfc_payload(tag)), 201


@app.route('/api/nfc-tags/<int:tag_id>', methods=['PATCH', 'DELETE'])
def nfc_tag_route(tag_id):
    tag = storage.nfc_tag(tag_id)
    if not tag:
        return jsonify({'error': 'unknown tag'}), 404
    if request.method == 'DELETE':
        # Every gate it is on must stay clearable without it — a tag-only gate
        # left with a day nothing clears would charge for it.
        for row in storage.qr_all_tags():
            if row['tag_id'] != tag_id:
                continue
            bare = _uncovered_if(row['node_id'], row['id'], None)
            if bare:
                return jsonify({'error': 'without this tag nothing could clear ' + row['node_label']
                                         + ' on ' + qr_judge.day_names(bare) + ' — give another tag those '
                                         'days, move the gate to link proof, or pause it first'}), 400
        # Its keys stay in config.json: they are the physical tag's, and
        # adding it again by UID finds them.
        storage.nfc_delete_tag(tag_id)
        return jsonify({'ok': True})
    d = request.get_json(silent=True) or {}
    if 'label' in d:
        label = (d.get('label') or '').strip()
        if not label:
            return jsonify({'error': 'a tag needs a name'}), 400
        tag = storage.nfc_rename_tag(tag_id, label)
    return jsonify(_nfc_payload(tag))


@app.route('/api/accountability/nodes/<int:id>/tags', methods=['POST'])
def post_accountability_tag(id):
    node = next((n for n in storage.qr_get_nodes() if n['id'] == id), None)
    if not node:
        return jsonify({'error': 'unknown node'}), 404
    d = request.get_json() or {}
    try:
        tag = storage.nfc_tag(int(d.get('tag_id')))
    except (TypeError, ValueError):
        tag = None
    if not tag:
        return jsonify({'error': 'pick a tag from the registry — set it up under Tags first'}), 400
    days = qr_judge.norm_days(d.get('days_of_week'))
    if days == '':
        return jsonify({'error': 'a tag needs at least one day'}), 400
    # A LIVE tag on a tag-only gate waits its 24h, so it is assigned paused
    # with the easing queued. On a link gate there is nothing to ease: the gate
    # is already clearable by link, and the tag only makes the evidence stronger.
    hard = (node.get('proof_mode') or 'link') == 'tag'
    row = storage.qr_assign_tag(id, tag['id'], days, active=0 if hard else 1)
    if not row:
        return jsonify({'error': 'that tag is already on this gate — give it more days instead'}), 409
    if hard:
        row['pending_live_at'] = storage.qr_pend_tag_live(row['id'])
    row['keys_set'] = tag['uid'].upper() in ntag.load_keys()
    return jsonify(row), 201


def _uncovered_if(node_id, assign_id, change, keyed=None):
    # The days a tag-only gate would be left with nothing to clear it, were
    # this assignment changed as described (`change` None = gone). The rule is
    # the judge's (uncovered_days); this only builds the list it is asked of.
    node = next((n for n in storage.qr_get_nodes() if n['id'] == node_id), None)
    if not node:
        return []
    tags = [t if t['id'] != assign_id else (dict(t, **change) if change is not None else None)
            for t in storage.qr_tags_for_node(node_id)]
    keyed = ntag.load_keys().keys() if keyed is None else keyed
    return qr_judge.uncovered_days(node, [t for t in tags if t],
                                   {str(u).upper() for u in keyed})


@app.route('/api/accountability/tags/<int:tag_id>', methods=['PATCH', 'DELETE'])
def patch_accountability_tag(tag_id):
    # tag_id is the ASSIGNMENT's: one tag on one gate.
    tag = next((t for t in storage.qr_all_tags() if t['id'] == tag_id), None)
    if not tag:
        return jsonify({'error': 'unknown tag'}), 404
    hard = (tag.get('proof_mode') or 'link') == 'tag'

    if request.method == 'DELETE':
        # A tag-only gate may not be left with a day nothing can clear: it
        # would charge for it. Named in words, with the ways out, rather than
        # silently loosening the gate to link proof.
        bare = _uncovered_if(tag['node_id'], tag_id, None)
        if bare:
            return jsonify({'error': 'without this tag nothing could clear ' + tag['node_label']
                                     + ' on ' + qr_judge.day_names(bare) + ' — give another tag those '
                                     'days, move the gate to link proof, or pause it first'}), 400
        storage.qr_delete_tag(tag_id)
        return jsonify({'ok': True})

    d = request.get_json(silent=True) or {}
    fields = {}
    if 'active' in d:
        want = 0 if storage.falsy(d.get('active')) else 1
        if want and not tag['active']:
            # Waking a tag up is the loosening — the same 24h a new one waits.
            if hard:
                return jsonify({'pending': True,
                                'apply_at': storage.qr_pend_tag_live(tag_id)})
            fields['active'] = 1
        elif not want and tag['active']:
            bare = _uncovered_if(tag['node_id'], tag_id, {'active': 0})
            if bare:
                return jsonify({'error': 'pausing it would leave nothing to clear '
                                         + tag['node_label'] + ' on ' + qr_judge.day_names(bare)}), 400
            storage.qr_unpend_tag(tag_id)      # a queued wake-up is off
            fields['active'] = 0
    if 'days_of_week' in d:
        # WHICH DAYS IT CLEARS (2026-11-05) — on the sheet, which of the
        # gate's schedule rows it is on. More days is another way to clear the
        # gate, so on a tag-only gate it waits 24h like a new tag; fewer lands
        # at once, unless it would leave a running day uncovered.
        want = qr_judge.norm_days(d.get('days_of_week'))
        if want == '':
            return jsonify({'error': 'a tag needs at least one day — take it off the gate instead'}), 400
        if want == tag.get('days_of_week'):
            storage.qr_unpend_tag_days(tag_id)  # back to what it is: the easing is off
        else:
            if hard and qr_judge.tag_days_loosen(tag.get('days_of_week'), want):
                return jsonify({'pending': True,
                                'apply_at': storage.qr_pend_tag_days(tag_id, want)})
            bare = _uncovered_if(tag['node_id'], tag_id, {'days_of_week': want})
            if bare:
                return jsonify({'error': 'nothing else clears ' + tag['node_label'] + ' on '
                                         + qr_judge.day_names(bare) + ' — give another tag those days '
                                         'first'}), 400
            storage.qr_unpend_tag_days(tag_id)  # the newest intent wins
            fields['days_of_week'] = want
    if not fields:
        return jsonify(tag)
    return jsonify(storage.qr_update_tag(tag_id, fields))


@app.route('/api/nfc-tags/<int:tag_id>/keys', methods=['PUT'])
def put_nfc_tag_keys(tag_id):
    """The tag's two AES keys — WRITE ONLY, and not into the database.

    They go to config.json beside the Beeminder token, for the same reason: the
    db is dumped into backups/ and pushed, so a key in the db is a key in git.
    Merged per tag rather than replacing the object, so entering the second
    tag's keys cannot wipe the first's — which is also why this is its own door
    instead of an entry in CONFIG_KEYS (a write-only blob nothing can read back
    cannot be edited one tag at a time).
    """
    tag = storage.nfc_tag(tag_id)
    if not tag:
        return jsonify({'error': 'unknown tag'}), 404
    d = request.get_json() or {}
    pair = {}
    for name, field in (('meta', 'meta'), ('mac', 'mac')):
        raw = re.sub(r'[^0-9A-Fa-f]', '', str(d.get(field) or ''))
        if len(raw) != 32:
            return jsonify({'error': 'the ' + name + ' key is 16 bytes — '
                                     '32 hex characters'}), 400
        pair[field] = raw.upper()
    keys = dict(_config_file().get('ntag_keys') or {})
    keys[tag['uid'].upper()] = pair
    _update_config({'ntag_keys': keys})
    return jsonify({'ok': True, 'keys_set': True})


@app.route('/api/nfc-tags/<int:tag_id>/keys', methods=['DELETE'])
def delete_nfc_tag_keys(tag_id):
    tag = storage.nfc_tag(tag_id)
    if not tag:
        return jsonify({'error': 'unknown tag'}), 404
    # Clearing the keys disarms the tag on every gate it is on — and each of
    # those gates must stay clearable.
    uid = tag['uid'].upper()
    keyed = {u.upper() for u in ntag.load_keys()} - {uid}
    for row in storage.qr_all_tags():
        if row['tag_id'] != tag_id or (row.get('proof_mode') or 'link') != 'tag':
            continue
        bare = _uncovered_if(row['node_id'], None, None, keyed)
        if bare:
            return jsonify({'error': 'clearing these keys would leave '
                                     + row['node_label'] + ' with no way to be '
                                     'cleared on ' + qr_judge.day_names(bare)}), 400
    keys = dict(_config_file().get('ntag_keys') or {})
    keys.pop(uid, None)
    _update_config({'ntag_keys': keys})
    return jsonify({'ok': True, 'keys_set': False})


@app.route('/api/accountability/nodes/<int:id>/taps')
def accountability_node_taps(id):
    """DID THE TAP LAND — the last few, refused ones included.

    A READ, and only a read. It exists because the tap is the one part of a
    hard gate that happens away from the app: you hold a phone to a tag and
    the app has nothing to say about it unless the tap verified. Refusals now
    have somewhere to live (qr_tap_attempt), so this serves both halves in one
    list, newest first, with the reason attached.

    Nothing here is a judgment. The judge reads qr_scan and has never heard of
    this table — a refusal that could reach the money path is a refusal that
    could clear a gate.
    """
    if not any(n['id'] == id for n in storage.qr_get_nodes()):
        return jsonify({'error': 'unknown gate'}), 404
    out = []
    for t in storage.qr_recent_taps(id):
        out.append(dict(t, at=_scan_local_hhmm(t['tapped_at'], '%m-%d %H:%M')))
    return jsonify(out)


@app.route('/api/accountability/nodes/<int:id>/overrides', methods=['POST'])
def post_accountability_override(id):
    d = request.get_json() or {}
    date = d.get('date', '')
    nodes = {n['id']: n for n in storage.qr_get_nodes()}
    if id not in nodes or not _YMD_RE.match(date):
        return jsonify({'error': 'unknown node or bad date'}), 400
    # The gate as it will be on THAT day: a day off stamps the window it would
    # have had, not today's, when a change is queued to govern it.
    node = storage.qr_node_as_of(nodes[id], date) or nodes[id]

    # CALLING THE DAY OFF is a day-level statement, so it is made here — on the
    # gate's day surface — and not with the view-only dismissal the timeline
    # hands blocks and events. Those have no money path; this one does, and a
    # gesture that hid the pill without telling the judge left the day charging
    # while the calendar said it was gone.
    #
    # The window is RESOLVED SERVER-SIDE and stamped onto the row: the client
    # does not get to say which window it is calling off, and the row records
    # what was actually skipped. A skip on a day that already carries a dragged
    # window keeps that window, because resolve_window reads the override first.
    # THREE STATES A DAY CAN BE IN (2026-10-21, Quentin's instruction): ON (it
    # charges), CALLED OFF (it draws and clips the calendar, and costs
    # nothing), HIDDEN (called off AND not drawn, so it clips nothing). Hiding
    # a day that is on calls it off; putting a day back on un-hides it — a
    # day that charges is never hidden.
    if 'skipped' in d or 'hidden' in d:
        existing = storage.qr_get_override(id, date) or {}
        was_off = bool(existing.get('skipped'))
        if 'hidden' in d:
            hide = bool(d['hidden'])
            off, hidden = (True if hide else None), hide
        else:
            off = bool(d['skipped'])
            hidden = None if off else False
        # Going off LOOSENS — same 24h lock the drag takes, so tonight's gate
        # cannot be dodged tonight. Un-skipping re-commits the day, which is a
        # tightening, and tightening is always allowed to land at once. It
        # cannot reach backwards either: a day the judge has already frozen as
        # 'n/a' stays 'n/a' (qr_judgment_exists), so re-committing a past day
        # is inert rather than retroactively chargeable. Hiding or showing a
        # day that is already off changes nothing the judge reads.
        if off and not was_off and qr_judge.override_locked(node, date):
            return jsonify({'error': 'Locked — deadline within 24h'}), 403
        w = qr_judge.resolve_window(node, date)
        # Back on: the window the day was moved to stays (a called-off day's
        # window moves freely, so that is where it was put). A row that then
        # only agrees with the window beneath it is no change, and goes.
        beneath = qr_judge.resolve_window(node, date, override=False)
        if off is False and (w[0], w[1], w[2] or 0) == (beneath[0], beneath[1], beneath[2] or 0):
            storage.qr_delete_override(id, date)
        else:
            storage.qr_set_override(id, date, w[0], w[1], w[2], skipped=off, hidden=hidden)
        ov = storage.qr_get_override(id, date) or {}
        return jsonify({'ok': True, 'skipped': bool(ov.get('skipped')), 'hidden': bool(ov.get('hidden'))})

    offset = d.get('window_end_offset_days') or 0
    # Within 24h of the deadline the day can still be TIGHTENED — a window
    # inside the one in force — and nothing else (qr_judge.window_tightens).
    # A called-off day is the exception (_window_moves_freely).
    if not _window_moves_freely(id, date) and qr_judge.override_locked(node, date) \
            and not qr_judge.window_tightens(node, date, (d['window_start'], d['window_end'], offset)):
        return jsonify({'error': 'Locked — within 24h of the deadline a day can only be tightened'}), 403
    # A deadline dragged above its own opening is an unsatisfiable gate — the
    # window would be empty and every day would judge absent. Never past the
    # opening. (The drag is bounded client
    # side too; this is the lock on the money path.)
    span = qr_judge._hhmm_min(d['window_end']) + offset * 1440 - qr_judge._hhmm_min(d['window_start'])
    if span < 0:
        return jsonify({'error': 'A deadline cannot come before the window opens'}), 400
    # Nor more than a day after it: a window whose OPENING slid past midnight
    # (a translated night gate) read as 03:00 today → 04:00 tomorrow, 25h open.
    if span > 1440:
        return jsonify({'error': 'A window cannot be open for more than a day'}), 400
    storage.qr_set_override(id, date, d['window_start'], d['window_end'], offset)
    return jsonify({'ok': True})


# A CALLED-OFF DAY'S WINDOW MOVES FREELY, lock or no lock (2026-10-21,
# Quentin's instruction). The lock stops a commitment being made easier as it
# comes due; a called-off day has none, and putting it back re-commits it at
# whatever window it then holds — tighter than off, whichever way the window
# moved. Moving it keeps the day off (qr_set_override leaves `skipped` alone).
# A judged day is frozen and still refuses.
def _window_moves_freely(node_id, ymd):
    ov = storage.qr_get_override(node_id, ymd)
    return bool(ov and ov.get('skipped')) and not storage.qr_judgment_exists(node_id, ymd)


# Removing a day's window override puts the day back on the window beneath it
# — allowed inside the 24h lock only when THAT is a tightening.
def _remove_override_locked(node, ymd, now=None):
    if not qr_judge.override_locked(node, ymd, now):
        return False
    beneath = qr_judge.resolve_window(node, ymd, override=False)
    return not qr_judge.window_tightens(node, ymd, beneath)


@app.route('/api/accountability/nodes/<int:id>/overrides/<date>', methods=['DELETE'])
def delete_accountability_override(id, date):
    nodes = {n['id']: n for n in storage.qr_get_nodes()}
    if id not in nodes or not _YMD_RE.match(date):
        return jsonify({'error': 'unknown node or bad date'}), 400
    # Removal is gated too: dropping an override that made a day HARDER would
    # otherwise be a loophole back to the slacker default. A SKIPPED day is the
    # one exception — deleting that row puts the gate back on duty, which is a
    # tightening, and refusing it would be refusing to re-commit.
    existing = storage.qr_get_override(id, date)
    if not (existing and existing.get('skipped')) and _remove_override_locked(
            storage.qr_node_as_of(nodes[id], date) or nodes[id], date):
        return jsonify({'error': 'Locked — within 24h of the deadline a day can only be tightened'}), 403
    storage.qr_delete_override(id, date)
    return jsonify({'ok': True})


# Client mode (PT_SERVER): the backend lives on a remote host; this process
# owns only the windows and a localhost bridge for the global hotkeys.
_CLIENT_SERVER = os.environ.get('PT_SERVER', '').rstrip('/')
# OFF UNTIL THE SERVER SAYS OTHERWISE (2026-12-01, Quentin's report: the panel
# came up at some launches with its switch off). The setting is read over the
# tailnet at launch, and a read that failed — a laptop just woken — came back
# as an empty dict, which read as "not hidden". A panel that is off and appears
# is the bug; one that is on and arrives a few seconds late is not.
_client_panel_hidden = True
# THE COACH (coach.py): its Claude Code session lives in THIS process, beside
# the windows, because the laptop is where Claude Code is signed in. Made in
# __main__ once the server's address is known.
_coach = None


def _coach_emit(evt):
    if _main_window:
        _main_window.evaluate_js('coachHear(%s)' % json.dumps(evt))


# THE PHOTO JUDGE (photo_judge.py) runs here for the coach's reason; when it
# has judged or announced something, the day on screen re-reads its gates.
def _photo_emit():
    if _main_window:
        _main_window.evaluate_js('photoGatesHeard()')


class WindowApi:
    # Underscored for the reason PanelApi's is: pywebview walks public attributes.
    _window = None

    # Called from the main window's JS (the Engage eye / Settings toggle).
    # Local mode flips the setting directly; client mode asks the server to
    # flip it and mirrors the result onto the local window.
    def toggle_panel(self):
        global _client_panel_hidden
        if _CLIENT_SERVER:
            hidden = not _client_panel_hidden
            try:
                req = urllib.request.Request(_CLIENT_SERVER + '/api/panel/toggle', method='POST')
                with urllib.request.urlopen(req, timeout=5) as r:
                    hidden = json.loads(r.read().decode()).get('hidden', hidden)
            except Exception:
                pass
            _client_panel_hidden = hidden
        else:
            hidden = not _panel_toggled_off()
            storage.set_setting('panel_hidden', '1' if hidden else '0')
        if _panel_window:
            if hidden:
                _panel_window.hide()
            else:
                _panel_show()
        return hidden

    # The main window flipped its own document; the panel is another document
    # in another window and follows here. One implementation for both launch
    # modes, like toggle_panel above — in client mode the windows live in THIS
    # process, which is exactly why the call comes through the api object
    # rather than the route.
    def set_privacy(self, on):
        global _privacy_on
        _privacy_on = bool(on)
        js = 'true' if _privacy_on else 'false'
        if _panel_window:
            _panel_window.evaluate_js('npSetPrivacy(%s)' % js)
        # The other app window follows too (the main one, or the clarify strip).
        for w in (_main_window, _clarify_window):
            if w and w is not self._window:
                w.evaluate_js('setPrivacy(%s)' % js)
        return _privacy_on

    # EVERY DOWNLOAD LANDS IN THE DOWNLOADS FOLDER (2026-09-23, Quentin's
    # instruction). The window's webview drops a page's downloads unless told
    # otherwise, asks where to put each one when it is told, and on macOS cannot
    # save a file the page made itself — so the page hands the file here and it
    # is written straight into ~/Downloads of THIS machine (the laptop, in
    # client mode too: the windows live in this process). Never overwrites: a
    # second export the same day is "name (1).md". Returns where it went.
    def save_download(self, name, text):
        folder = os.path.join(os.path.expanduser('~'), 'Downloads')
        base, ext = os.path.splitext(os.path.basename(name) or 'download')
        path = os.path.join(folder, base + ext)
        n = 1
        while os.path.exists(path):
            path = os.path.join(folder, f'{base} ({n}){ext}')
            n += 1
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        return path

    # The Coach page's three calls (coachSend / coachLoad in app.js).
    def coach_history(self):
        return _coach.history() if _coach else {'available': False, 'messages': []}

    def coach_send(self, kind, text, context, docs):
        return _coach.send(kind, text, context, docs)

    def coach_reset(self):
        return _coach.reset()

    # The Calendar page's "Google ↗": Ctrl+Alt+G's way in from the app. From
    # here the app is in front, so showing it also brings it forward.
    def gcal_show(self):
        if not (_gcal_window and _hidden_loaded):
            return False
        _gcal_bring()
        return True

    # The strip's pick, made on this window's page (stripTell in app.js).
    def clarify_hear(self, msg):
        return _clarify_hear(msg)


# The clarify window's page is the app, so it gets the app's api and three
# calls of its own.
class ClarifyApi(WindowApi):
    def app_pick(self, flow):
        _app_pick(flow)

    def app_show(self, target):
        _app_show(target)

    def clarify_hide(self):
        _clarify_hide()

    def clarify_changed(self):
        _clarify_changed()


def _remote_settings(server):
    try:
        with urllib.request.urlopen(server + '/api/settings', timeout=5) as r:
            return json.loads(r.read().decode())
    except Exception:
        return {}


# At launch, from what the server answered ({} = it did not): what the panel's
# switch is, and, unanswered, keep asking — the panel stays away until then.
def _client_panel_read(server, settings):
    global _client_panel_hidden
    _client_panel_hidden = not settings or settings.get('panel_hidden') == '1'
    if not settings:
        threading.Thread(target=_client_panel_settle, args=(server,), daemon=True).start()


def _client_panel_settle(server, wait=5):
    global _client_panel_hidden
    while not _quitting:
        time.sleep(wait)
        if not _client_panel_hidden:     # switched on meanwhile
            return
        settings = _remote_settings(server)
        if settings:
            if settings.get('panel_hidden') != '1':
                _client_panel_hidden = False
                if _panel_window:
                    _panel_show()
            return


# The hotkeys post to 127.0.0.1:5000 by design (loopback dodges Plucky). In
# client mode there is no local Flask, so a tiny stdlib bridge takes that
# port: panel marks are handled against the LOCAL windows (that is where the
# windows live now), and inbox capture/view is proxied to the server so
# inbox_cli.py works unchanged.
def _client_bridge():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _done(self, code=204, body=None):
            self.send_response(code)
            if body is not None:
                self.send_header('Content-Type', 'application/json')
            self.end_headers()
            if body is not None:
                self.wfile.write(body)

        def _proxy(self):
            length = int(self.headers.get('Content-Length') or 0)
            data = self.rfile.read(length) if length else None
            req = urllib.request.Request(_CLIENT_SERVER + self.path, data=data,
                                         method=self.command,
                                         headers={'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    self._done(r.status, r.read())
            except urllib.error.HTTPError as e:
                self._done(e.code, e.read())
            except Exception:
                self._done(502, b'{"error": "server unreachable"}')

        def do_GET(self):
            self._proxy()

        def do_POST(self):
            if self.path == '/api/panel/switch':
                if _panel_window and not _client_panel_hidden:
                    _panel_window.evaluate_js('npOpenSwitch()')
                self._done()
            elif self.path == '/api/panel/interrupted':
                if _panel_window and not _client_panel_hidden:
                    _panel_window.evaluate_js('npMarkInterrupted()')
                self._done()
            elif self.path == '/api/panel/privacy':
                # Privacy in client mode: both windows live HERE, so this is
                # the same answer the Flask route gives in local mode — a body
                # says which way, a bare POST is the global hotkey and toggles.
                global _privacy_on
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length).decode()) if length else {}
                _privacy_on = (not _privacy_on) if body.get('on') is None else bool(body['on'])
                _drive_privacy(_privacy_on)
                self._done()
            elif self.path == '/api/panel/hide':
                if _panel_window and not _client_panel_hidden:
                    _panel_window.hide()
                    threading.Timer(10, lambda: None if _panel_off() else _panel_show()).start()
                self._done()
            elif self.path == '/api/panel/clarify':
                _clarify_toggle()
                self._done()
            elif self.path == '/api/panel/gcal':
                _gcal_toggle()
                self._done()
            else:
                self._proxy()
                # A hotkey capture went through to the server — the laptop
                # main window should show it without a manual reload.
                if self.path == '/api/inbox' and _main_window:
                    try:
                        _main_window.evaluate_js('refreshTodoNow()')
                    except Exception:
                        pass

    port = int(os.environ.get('PT_BRIDGE_PORT', '5000'))
    HTTPServer(('127.0.0.1', port), Bridge).serve_forever()


def _active_monitor_origin():
    if sys.platform != 'win32':
        return 0, 0
    return _work_area()[:2]


# (left, top, right, bottom) of the work area of the monitor the cursor is on.
def _work_area():
    if sys.platform != 'win32':
        screens = webview.screens
        s = (screens() if callable(screens) else screens)[0]
        return s.x, s.y, s.x + s.width, s.y + s.height
    w = _monitor_rects(_cursor_monitor())[1]
    return w.left, w.top, w.right, w.bottom


def _cursor_monitor():
    user32 = ctypes.windll.user32
    pt = _POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST


# (the monitor's rectangle, its work area) — the work area is what is left
# once the taskbar and every appbar, the clarify strip included, are taken out.
def _monitor_rects(hmon):
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    ctypes.windll.user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi))
    return mi.rcMonitor, mi.rcWork


# THIS process's top-level window with that exact title. A title alone can
# name another instance's window — a second app, or a test beside the live one.
def _own_window(title):
    user32 = ctypes.windll.user32
    pid, hwnd = ctypes.c_ulong(), 0
    while True:
        hwnd = user32.FindWindowExW(None, ctypes.c_void_p(hwnd), None, title)
        if not hwnd:
            return None
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        if pid.value == os.getpid():
            return hwnd


def _panel_yield_to_app():
    # The NOW panel floats above every OTHER app, but it should not float above
    # the productivity app itself: the main window is 1400x900 in a ~1536x912
    # work area, so there is nowhere to move it to and the panel would always
    # sit over the tab rail. While one of our own windows is in the foreground,
    # drop the panel out of the topmost band so the main window covers it;
    # restore topmost the moment focus leaves the app. SetWindowPos is safe to
    # call across threads (pywebview's on_top setter touches WinForms directly,
    # which is not), and the panel is found by exact title like inbox.ahk does.
    user32 = ctypes.windll.user32
    # c_void_p, not a plain int: the HWND_TOPMOST/HWND_NOTOPMOST sentinels are
    # negative, and ctypes would marshal them as 32-bit ints, so SetWindowPos
    # gets a truncated handle and fails (returns 0, z-order unchanged).
    HWND_TOPMOST = ctypes.c_void_p(-1)
    # NOSIZE | NOMOVE | NOACTIVATE | ASYNCWINDOWPOS (the panel belongs to the GUI
    # thread, so post the request instead of blocking this one on it).
    KEEP_PLACE = 0x0001 | 0x0002 | 0x0010 | 0x4000
    GWL_EXSTYLE, WS_EX_TOPMOST = -20, 0x8
    GW_HWNDNEXT = 2
    pid = ctypes.c_ulong()
    ours = os.getpid()
    while True:
        time.sleep(0.3)
        hwnd = _own_window('NOW')
        if not hwnd:
            continue
        fg = user32.GetForegroundWindow()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        # Query the live z-order every tick instead of tracking state, so
        # anything else that reorders the panel (Ctrl+Alt+M's hide/show, a
        # resize, the user raising a window) self-heals on the next tick.
        # The clarify strip counts as another app here: it stands beside the
        # browser, and the panel should stay up over the browser while it does.
        if pid.value != ours or fg == _own_window('Clarify'):
            if not user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST:
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, KEEP_PLACE)
        elif fg != hwnd and user32.GetWindow(fg, GW_HWNDNEXT) != hwnd:
            # Sink the panel to DIRECTLY BENEATH the focused window. HWND_NOTOPMOST
            # is not enough on its own: it only moves the panel to the top of the
            # non-topmost band, which is still above the app window Windows just
            # raised — that is why the panel stayed over the app when you switched
            # back to it. Inserting after a non-topmost window clears the topmost
            # style too, so this one call does both. Skipped when the panel itself
            # has focus (Ctrl+Alt+S), where it must stay visible to be typed into.
            user32.SetWindowPos(hwnd, ctypes.c_void_p(fg), 0, 0, 0, 0, KEEP_PLACE)


HS_BEGIN = '-- >>> ef-exobrain hotkeys (managed — do not edit this block) >>>'
HS_END = '-- <<< ef-exobrain hotkeys <<<'


def _ensure_hammerspoon_config():
    # ~/.hammerspoon/init.lua loads inbox.lua by ABSOLUTE path, so moving the
    # repo unbinds every hotkey silently: Hammerspoon keeps running, the
    # dofile just fails, and nothing says so. Rewrite the line whenever it
    # does not point at this checkout. Returns True if the file changed.
    #
    # Only the marked block is ours. Anything else in init.lua belongs to the
    # user and is preserved.
    target = os.path.join(_REPO_DIR, 'inbox-hotkey', 'inbox.lua')
    if not os.path.exists(target):
        return False
    cfg_dir = os.path.expanduser(os.path.join('~', '.hammerspoon'))
    cfg = os.path.join(cfg_dir, 'init.lua')
    block = '%s\ndofile("%s")\n%s' % (HS_BEGIN, target, HS_END)
    try:
        existing = ''
        if os.path.exists(cfg):
            with open(cfg, encoding='utf-8') as f:
                existing = f.read()
        if block in existing:
            return False
        if HS_BEGIN in existing and HS_END in existing:
            head, rest = existing.split(HS_BEGIN, 1)
            updated = head + block + rest.split(HS_END, 1)[1]
        else:
            # First run here, or a pre-block install: drop any legacy line that
            # dofile'd an inbox.lua (that is the stale path) and its comment.
            kept = [ln for ln in existing.splitlines()
                    if 'inbox.lua' not in ln
                    and 'Productivity Tracker hotkeys' not in ln]
            while kept and not kept[-1].strip():
                kept.pop()
            updated = ('\n'.join(kept) + '\n\n' if kept else '') + block + '\n'
        os.makedirs(cfg_dir, exist_ok=True)
        with open(cfg, 'w', encoding='utf-8') as f:
            f.write(updated)
        print('Hammerspoon config pointed at', target)
        return True
    except OSError as e:
        print('Hammerspoon config not written:', e)
        return False


def _start_inbox_hotkeys():
    # Launch the global hotkey script (inbox-hotkey/inbox.ahk) alongside the app
    # so the shortcut boots both. It is its own AHK process and outlives us on
    # purpose — capture still works with the app closed. inbox.ahk is
    # #SingleInstance Force, so relaunching just replaces any live instance,
    # and the Startup-folder shortcut stays valid.
    if sys.platform == 'darwin':
        # Hammerspoon is the Mac AutoHotkey (inbox-hotkey/inbox.lua). It starts
        # at login on its own, but launching it here too keeps the parity that
        # any app launch path boots the hotkeys. -g = no focus steal; it is
        # single-instance by nature, and a missing install is a silent skip.
        if os.path.exists('/Applications/Hammerspoon.app'):
            if _ensure_hammerspoon_config():
                # The config changed, so a running Hammerspoon is holding the
                # old one — `open` alone does not re-read init.lua.
                subprocess.run(['killall', 'Hammerspoon'],
                               capture_output=True)
            subprocess.Popen(['open', '-ga', 'Hammerspoon'])
        return
    if sys.platform != 'win32':
        return
    exe = config.get('autohotkey_path', '')
    if not exe:
        for p in (r'C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe',
                  r'C:\Program Files\AutoHotkey\v2\AutoHotkey32.exe',
                  r'C:\Program Files\AutoHotkey\AutoHotkey.exe'):
            if os.path.exists(p):
                exe = p
                break
    # Relative to THIS FILE, not cwd: cwd is the data dir (PT_DATA_DIR), which
    # is deliberately outside the repo, and the script ships with the code.
    script = os.path.join(_REPO_DIR, 'inbox-hotkey', 'inbox.ahk')
    if not exe or not os.path.exists(exe) or not os.path.exists(script):
        return
    subprocess.Popen([exe, script], cwd=os.path.dirname(script),
                     creationflags=subprocess.CREATE_NO_WINDOW)


class PanelApi:
    # _window is underscored on purpose: pywebview walks the public attributes
    # of a js_api object to expose them to JS and recurses into any non-callable
    # object, which on a Window descends into native WinForms objects and blows
    # the recursion limit. A leading underscore keeps it out of that walk.
    def set_height(self, height):
        # Panel is pinned at the monitor's top-left, so it grows downward
        # (default NORTH|WEST anchor keeps the top edge fixed).
        global _panel_pending_height
        # Never resize a panel that is switched off — resize() is also a show
        # (SWP_SHOWWINDOW, see _panel_show). Keep the measurement for when it
        # comes back, so it returns at the size its content needs.
        if _panel_off():
            _panel_pending_height = int(height)
            return
        self._window.resize(320, int(height))


if __name__ == '__main__':

    # Built as a --console exe (the windowed bootloader is unreliable here), so
    # hide our own console window at startup — the pywebview windows are the UI.
    if getattr(sys, 'frozen', False):
        try:
            ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 0)
        except Exception:
            pass

    # ── Three launch modes ────────────────────────────────────
    # PT_HEADLESS=1        server (Oracle VM): Flask only, no windows/hotkeys
    # PT_SERVER=http://…   client (laptop): windows + hotkey bridge, no Flask/db
    # (neither)            local all-in-one, unchanged

    if os.environ.get('PT_HEADLESS'):
        storage.init_db()
        port = int(os.environ.get('PT_PORT', '5000'))
        print(f'Headless server mode — Flask on 0.0.0.0:{port}, no windows.')
        threading.Thread(target=_plan_notice_loop, daemon=True).start()
        app.run(host='0.0.0.0', port=port, use_reloader=False)
        sys.exit(0)

    if webview is None:
        print('pywebview is not installed — set PT_HEADLESS=1 to run as a server.')
        sys.exit(1)

    if _CLIENT_SERVER:
        base = _CLIENT_SERVER
        launch_settings = _remote_settings(base)
        _client_panel_read(base, launch_settings)
        panel_hidden = _client_panel_hidden
        _start_inbox_hotkeys()
        threading.Thread(target=_client_bridge, daemon=True).start()
        print(f'Client mode — windows on {base}, hotkey bridge on 127.0.0.1:5000.')
    else:
        base = 'http://localhost:5000'
        storage.init_db()
        _start_inbox_hotkeys()
        # 0.0.0.0 so the phone's browser can use the app over the same WiFi.
        try:
            _probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _probe.connect(('8.8.8.8', 80))
            print(f'Phone URL: http://{_probe.getsockname()[0]}:5000')
            _probe.close()
        except Exception:
            pass
        t = threading.Thread(target=lambda: app.run(host='0.0.0.0', port=5000, use_reloader=False))
        t.daemon = True
        t.start()
        threading.Thread(target=_plan_notice_loop, daemon=True).start()
        launch_settings = storage.get_settings()
        panel_hidden = _panel_toggled_off()

    _coach = coach.Coach(base, _REPO_DIR, _coach_emit)
    photo_judge.PhotoJudge(base, _photo_emit).start()
    main_api = WindowApi()
    main_window = webview.create_window(
        MAIN_TITLE,
        base,
        width=430,
        height=930,
        js_api=main_api,
        # The page's own ground (style.css `--bg`), so the window opens in the
        # app's colour instead of flashing white until the page paints.
        background_color='#f6f7f9' if launch_settings.get('theme') == 'light' else '#0d0d0d',
    )
    main_api._window = main_window
    origin_x, origin_y = _active_monitor_origin()
    panel_api = PanelApi()
    panel_window = webview.create_window(
        'NOW',
        base + '/panel',
        width=320,
        height=84,  # panel.js re-measures and hugs its content on first render
        frameless=True,
        on_top=True,
        easy_drag=False,  # pinned to the top-left; not draggable (hide via Ctrl+Alt+M)
        x=origin_x + 16,
        y=origin_y + 16,
        js_api=panel_api,
        hidden=panel_hidden,  # the Panel toggle persists across launches
    )
    panel_api._window = panel_window
    _panel_window = panel_window
    _main_window = main_window
    # Hidden until Ctrl+Alt+O; _clarify_place puts it on the right edge then.
    # It opens on pywebview's blank page: its own is loaded by
    # _load_hidden_windows below.
    clarify_api = ClarifyApi()
    _clarify_window = webview.create_window(
        'Clarify',
        None,
        width=CLARIFY_W,
        height=930,
        frameless=True,
        on_top=True,
        easy_drag=False,
        hidden=True,
        js_api=clarify_api,
    )
    clarify_api._window = _clarify_window
    _gcal_window = _gcal_create()

    # THE DAY FIRST, THEN THE HIDDEN WINDOWS (2026-11-21, Quentin's
    # instruction: "improve the boot up speed"). The Clarify strip and the
    # Google Calendar window stay hidden until their keys, but they loaded the
    # whole app and Google Calendar at the same moment the main window did,
    # and the VM answered two launch batches at once: the day drew ~0.6s
    # later (measured on the laptop, hidden windows, median of three). They
    # are still MADE here — a window made after start is built before
    # anything can hook it, so `_gcal_hook` would never run — but their pages
    # load once the main window has loaded and had HIDDEN_WINDOWS_AFTER_S for
    # its reads. Until then their keys do nothing (`_hidden_loaded`).
    def _load_hidden_windows():
        global _hidden_loaded
        if _quitting:
            return
        _clarify_window.load_url(base + '/clarify')
        _gcal_load()
        _hidden_loaded = True

    hidden_timer = []

    def _main_loaded():  # every load fires it; the first one counts
        if not hidden_timer:
            hidden_timer.append(threading.Timer(HIDDEN_WINDOWS_AFTER_S, _load_hidden_windows))
            hidden_timer[0].start()

    main_window.events.loaded += _main_loaded

    def _close_panel(*args):
        global _quitting
        _quitting = True
        panel_window.destroy()
        _clarify_window.destroy()
        _gcal_window.destroy()

    main_window.events.closed += _close_panel
    if sys.platform == 'win32':
        threading.Thread(target=_panel_yield_to_app, daemon=True).start()
    # The windows KEEP their cookies and storage (2026-11-17; private mode
    # before), so the Google Calendar window stays signed in. The rest of the
    # app keeps localStorage across launches now too; sessionStorage (privacy
    # mode) still starts empty every launch.
    webview.start(private_mode=False, storage_path=_webview_storage())
