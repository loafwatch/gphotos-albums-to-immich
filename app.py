"""
Google Photos -> Immich album filer.

Pick photos in Google Photos (via the official Picker API), type an album
name, and this app finds the same photos in your Immich library and adds
them to an Immich album of that name. Nothing is uploaded or downloaded:
it only matches by filename + capture time and files existing assets.
"""

import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from flask import Flask, abort, jsonify, redirect, request, session

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
ALLOWED_EMAILS = {
    e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()
}
IMMICH_URL = os.environ.get("IMMICH_URL", "http://immich_server:2283").rstrip("/")
IMMICH_API_KEY = os.environ.get("IMMICH_API_KEY", "")
# Max gap between Google's capture time and Immich's when the filename matches.
# 14h covers photos whose EXIF had no timezone and got read as UTC by one side.
MATCH_TOLERANCE_HOURS = float(os.environ.get("MATCH_TOLERANCE_HOURS", "14"))
# Window for the fallback "same capture time, different filename" match.
TIME_ONLY_WINDOW_SECONDS = float(os.environ.get("TIME_ONLY_WINDOW_SECONDS", "2"))

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
PICKER_API = "https://photospicker.googleapis.com/v1"
SCOPES = "openid email https://www.googleapis.com/auth/photospicker.mediaitems.readonly"

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=BASE_URL.startswith("https://"),
)

# Server-side stores (in memory: a restart just means signing in again).
_lock = threading.Lock()
TOKENS = {}    # uid -> {"access_token", "expires_at", "email"}
PREVIEWS = {}  # picker session id -> match result awaiting confirmation
PENDING_STATES = {}  # oauth state -> issued-at; checked server-side so a lost cookie can't break sign-in


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------

def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    with _lock:
        tok = TOKENS.get(uid)
    if not tok or tok["expires_at"] < time.time() + 30:
        return None
    return tok


def require_user():
    tok = current_user()
    if not tok:
        abort(401)
    return tok


@app.get("/login")
def login():
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for k in [k for k, t in PENDING_STATES.items() if now - t > 900]:
            PENDING_STATES.pop(k, None)
        PENDING_STATES[state] = now
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": f"{BASE_URL}/oauth/callback",
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "prompt": "select_account",
        "include_granted_scopes": "true",
    }
    if len(ALLOWED_EMAILS) == 1:
        params["login_hint"] = next(iter(ALLOWED_EMAILS))
    return redirect(f"{GOOGLE_AUTH_URL}?{urlencode(params)}")


@app.get("/oauth/callback")
def oauth_callback():
    if request.args.get("error"):
        return page_message(f"Google sign-in failed: {request.args['error']}"), 400
    state = request.args.get("state", "")
    with _lock:
        issued = PENDING_STATES.pop(state, None)
    if not issued or time.time() - issued > 900:
        app.logger.warning("OAuth callback with unknown/expired state (app restarted or stale tab?)")
        return page_message("That sign-in link has expired. Please sign in again."), 400

    r = requests.post(GOOGLE_TOKEN_URL, data={
        "code": request.args.get("code"),
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": f"{BASE_URL}/oauth/callback",
        "grant_type": "authorization_code",
    }, timeout=15)
    if r.status_code != 200:
        return page_message(f"Token exchange failed: {r.text}"), 400
    tok = r.json()

    granted = tok.get("scope", "")
    if "photospicker.mediaitems.readonly" not in granted:
        return page_message("Google Photos access wasn't granted. Sign in again and tick the Google Photos box."), 400

    info = requests.get(GOOGLE_USERINFO_URL,
                        headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=15).json()
    email = (info.get("email") or "").lower()
    if not info.get("email_verified") or not ALLOWED_EMAILS or email not in ALLOWED_EMAILS:
        return page_message(f"{email or 'That account'} isn't allowed to use this app."), 403

    uid = secrets.token_urlsafe(24)
    with _lock:
        TOKENS[uid] = {
            "access_token": tok["access_token"],
            "expires_at": time.time() + int(tok.get("expires_in", 3600)),
            "email": email,
        }
    session.clear()
    session["uid"] = uid
    return redirect("/")


@app.get("/logout")
def logout():
    uid = session.pop("uid", None)
    if uid:
        with _lock:
            TOKENS.pop(uid, None)
    return redirect("/")


# --------------------------------------------------------------------------
# Google Photos Picker
# --------------------------------------------------------------------------

def picker(method, path, tok, **kw):
    r = requests.request(method, f"{PICKER_API}{path}",
                         headers={"Authorization": f"Bearer {tok['access_token']}"},
                         timeout=30, **kw)
    if r.status_code == 401:
        abort(401)
    if r.status_code >= 400:
        raise RuntimeError(f"Google Photos API error {r.status_code}: {r.text}")
    return r.json() if r.content else {}


def parse_duration(s, default=5.0):
    m = re.match(r"^([\d.]+)s$", s or "")
    return float(m.group(1)) if m else default


@app.post("/api/picker")
def create_picker_session():
    tok = require_user()
    s = picker("POST", "/sessions", tok, json={})
    return jsonify(id=s["id"], pickerUri=s["pickerUri"])


@app.get("/api/picker/<sid>")
def poll_picker_session(sid):
    tok = require_user()
    s = picker("GET", f"/sessions/{sid}", tok)
    pc = s.get("pollingConfig") or {}
    return jsonify(
        mediaItemsSet=bool(s.get("mediaItemsSet")),
        pollInterval=parse_duration(pc.get("pollInterval"), 4.0),
        timeoutIn=parse_duration(pc.get("timeoutIn"), 0) if pc.get("timeoutIn") else None,
    )


def list_picked_items(sid, tok):
    items, page = [], None
    while True:
        params = {"sessionId": sid, "pageSize": 100}
        if page:
            params["pageToken"] = page
        data = picker("GET", "/mediaItems", tok, params=params)
        items.extend(data.get("mediaItems", []))
        page = data.get("nextPageToken")
        if not page:
            return items


def delete_picker_session(sid, tok):
    try:
        picker("DELETE", f"/sessions/{sid}", tok)
    except Exception:
        pass  # sessions expire on their own anyway


# --------------------------------------------------------------------------
# Immich
# --------------------------------------------------------------------------

_http = requests.Session()


def immich(method, path, **kw):
    r = _http.request(method, f"{IMMICH_URL}/api{path}",
                      headers={"x-api-key": IMMICH_API_KEY, "Accept": "application/json"},
                      timeout=60, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Immich API error {r.status_code} on {path}: {r.text}")
    return r.json() if r.content else None


def immich_search(**filters):
    body = {"size": 1000, "withDeleted": False, **filters}
    data = immich("POST", "/search/metadata", json=body)
    return (data or {}).get("assets", {}).get("items", [])


def parse_ts(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    # trim fractional seconds beyond microseconds, which fromisoformat rejects on older Pythons
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def norm_stem(filename):
    """'PXL_20261012_101010123.MP.jpg' -> 'pxl_20261012_101010123'"""
    stem = os.path.splitext(filename or "")[0].lower()
    stem = re.sub(r"([._-]mp|~\d+|\(\d+\))$", "", stem)
    return stem


def time_gap(asset, when):
    """Smallest gap (seconds) between Google's time and either of Immich's times.
    localDateTime is read as UTC on purpose: it catches EXIF with no timezone."""
    gaps = []
    for key in ("fileCreatedAt", "localDateTime"):
        t = parse_ts(asset.get(key))
        if t:
            gaps.append(abs((t - when).total_seconds()))
    return min(gaps) if gaps else None


def match_item(item):
    """Return dict describing how a picked Google item maps to an Immich asset."""
    mf = item.get("mediaFile") or {}
    filename = mf.get("filename") or ""
    when = parse_ts(item.get("createTime"))
    kind = "VIDEO" if item.get("type") == "VIDEO" else "IMAGE"
    out = {"filename": filename, "createTime": item.get("createTime"), "assetId": None, "how": None}
    if not when:
        out["reason"] = "No capture time from Google"
        return out

    # 1) filename match, best capture-time agreement wins
    stem = norm_stem(filename)
    candidates = {}
    queries = {filename, os.path.splitext(filename)[0]} - {""}
    for q in queries:
        for a in immich_search(originalFileName=q):
            candidates[a["id"]] = a
    tol = MATCH_TOLERANCE_HOURS * 3600
    best, best_gap = None, None
    for a in candidates.values():
        if norm_stem(a.get("originalFileName")) != stem:
            continue
        gap = time_gap(a, when)
        if gap is None or gap > tol:
            continue
        if best_gap is None or gap < best_gap:
            best, best_gap = a, gap
    if best:
        out.update(assetId=best["id"], how="filename",
                   immichName=best.get("originalFileName"), gapSeconds=round(best_gap))
        return out

    # 2) fallback: exactly one asset of the same type taken at the same moment
    w = timedelta(seconds=TIME_ONLY_WINDOW_SECONDS)
    hits = immich_search(takenAfter=(when - w).isoformat(), takenBefore=(when + w).isoformat(), type=kind)
    if len(hits) == 1:
        out.update(assetId=hits[0]["id"], how="time-only", immichName=hits[0].get("originalFileName"))
        return out

    out["reason"] = ("Several Immich photos taken at that moment, none with this filename"
                     if hits else "Not found in Immich")
    return out


def find_album(name):
    albums = immich("GET", "/albums") or []
    exact = [a for a in albums if a.get("albumName") == name]
    if exact:
        return exact[0]
    loose = [a for a in albums if (a.get("albumName") or "").strip().lower() == name.strip().lower()]
    return loose[0] if loose else None


def add_to_album(name, asset_ids):
    album = find_album(name)
    created = False
    if not album:
        album = immich("POST", "/albums", json={"albumName": name})
        created = True
    added = already = failed = 0
    for i in range(0, len(asset_ids), 500):
        chunk = asset_ids[i:i + 500]
        res = immich("PUT", f"/albums/{album['id']}/assets", json={"ids": chunk}) or []
        for r in res:
            if r.get("success"):
                added += 1
            elif r.get("error") == "duplicate":
                already += 1
            else:
                failed += 1
    return {"albumId": album["id"], "albumName": album.get("albumName", name),
            "created": created, "added": added, "alreadyInAlbum": already, "failed": failed}


# --------------------------------------------------------------------------
# Matching + filing endpoints
# --------------------------------------------------------------------------

@app.get("/api/albums")
def list_albums():
    require_user()
    albums = immich("GET", "/albums") or []
    return jsonify(sorted({a["albumName"] for a in albums if a.get("albumName")}, key=str.lower))


@app.post("/api/picker/<sid>/preview")
def preview(sid):
    tok = require_user()
    items = list_picked_items(sid, tok)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(match_item, items))
    # de-duplicate: two Google items could resolve to one Immich asset
    asset_ids = list(dict.fromkeys(r["assetId"] for r in results if r["assetId"]))
    summary = {
        "picked": len(items),
        "matched": sum(1 for r in results if r["assetId"]),
        "byFilename": sum(1 for r in results if r["how"] == "filename"),
        "timeOnly": [r for r in results if r["how"] == "time-only"],
        "unmatched": [r for r in results if not r["assetId"]],
        "uniqueAssets": len(asset_ids),
    }
    with _lock:
        PREVIEWS[sid] = {"assetIds": asset_ids, "uid": session.get("uid"), "at": time.time()}
        # drop stale previews
        for k in [k for k, v in PREVIEWS.items() if time.time() - v["at"] > 3600]:
            PREVIEWS.pop(k, None)
    return jsonify(summary)


@app.post("/api/picker/<sid>/commit")
def commit(sid):
    tok = require_user()
    name = ((request.get_json(silent=True) or {}).get("albumName") or "").strip()
    if not name:
        return jsonify(error="Album name is required"), 400
    with _lock:
        prev = PREVIEWS.pop(sid, None)
    if not prev or prev["uid"] != session.get("uid"):
        return jsonify(error="Preview expired, pick the photos again"), 400
    if not prev["assetIds"]:
        return jsonify(error="Nothing matched, so nothing to add"), 400
    result = add_to_album(name, prev["assetIds"])
    delete_picker_session(sid, tok)
    return jsonify(result)


@app.post("/api/picker/<sid>/cancel")
def cancel(sid):
    tok = require_user()
    with _lock:
        PREVIEWS.pop(sid, None)
    delete_picker_session(sid, tok)
    return jsonify(ok=True)


@app.errorhandler(401)
def unauth(_):
    if request.path.startswith("/api/"):
        return jsonify(error="signed_out"), 401
    return redirect("/login")


@app.errorhandler(RuntimeError)
def runtime_error(e):
    return jsonify(error=str(e)), 502


@app.get("/healthz")
def healthz():
    return "ok"


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

STYLE = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--muted:#667085;--line:#e3e6eb;--accent:#4250af;--ok:#1f7a4d;--warn:#a15c07;--bad:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#111318;--card:#1a1d24;--ink:#e7e9ee;--muted:#9aa3b2;--line:#2a2f3a;--accent:#8c9cff;--ok:#5cc28d;--warn:#e0a33a;--bad:#f07a6e}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:640px;margin:48px auto;padding:0 20px}
h1{font-size:22px;margin:0 0 4px}p.sub{color:var(--muted);margin:0 0 24px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin-bottom:16px}
label{display:block;font-weight:600;margin-bottom:6px}
input[type=text]{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit}
button,.btn{display:inline-block;padding:10px 16px;border-radius:8px;border:0;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button.secondary{background:transparent;color:var(--ink);border:1px solid var(--line)}
button:disabled{opacity:.5;cursor:default}
.row{display:flex;gap:10px;margin-top:14px;flex-wrap:wrap}
.status{color:var(--muted);margin-top:12px;min-height:1.5em}
.stat{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--line)}.stat:last-child{border:0}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
details{margin-top:10px}summary{cursor:pointer;font-weight:600}
ul.files{margin:8px 0 0;padding-left:18px;font-size:13px;color:var(--muted);max-height:240px;overflow:auto}
.top{display:flex;justify-content:space-between;align-items:baseline}.top a{color:var(--muted);font-size:13px}
"""


def page_message(msg):
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Albums to Immich</title><style>{STYLE}</style><main><div class=card>"
            f"<p>{msg}</p><a class=btn href='/login'>Sign in again</a></div></main>")


INDEX = """<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Albums to Immich</title><style>__STYLE__</style>
<main>
<div class=top><h1>Google Photos albums → Immich</h1><a href="/logout">Sign out (__EMAIL__)</a></div>
<p class=sub>Pick photos in Google Photos and they'll be filed into an Immich album. Nothing is uploaded; existing Immich photos are matched by filename and capture time.</p>

<div class=card id=step1>
  <label for=album>Immich album name</label>
  <input type=text id=album list=albums placeholder="e.g. Whitby October 2026" autocomplete=off>
  <datalist id=albums></datalist>
  <div class=row><button id=pick>Pick photos in Google Photos</button></div>
  <div class=status id=status></div>
</div>

<div class=card id=result hidden></div>
</main>
<script>
const $ = s => document.querySelector(s);
let sid = null, polling = false;

async function api(path, opts={}) {
  const r = await fetch(path, {method: opts.method||'GET', headers:{'Content-Type':'application/json'},
                               body: opts.body ? JSON.stringify(opts.body) : undefined});
  if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}
const status = (t, cls='') => { const s=$('#status'); s.textContent=t; s.className='status '+cls; };
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

api('/api/albums').then(list => { $('#albums').innerHTML = list.map(n => `<option value="${esc(n)}">`).join(''); }).catch(()=>{});

$('#pick').onclick = async () => {
  const name = $('#album').value.trim();
  if (!name) { status('Type an album name first.', 'warn'); $('#album').focus(); return; }
  // open the window synchronously so popup blockers allow it
  const win = window.open('about:blank', 'gphotos_picker', 'width=1100,height=800');
  $('#pick').disabled = true; $('#result').hidden = true;
  try {
    const s = await api('/api/picker', {method:'POST'});
    sid = s.id;
    if (win) win.location = s.pickerUri.replace(/\\/$/, '') + '/autoclose';
    else window.open(s.pickerUri, '_blank');
    status('Choose the photos in the Google Photos window, then click Done there…');
    await waitForPick();
    status('Matching against Immich…');
    const p = await api(`/api/picker/${sid}/preview`, {method:'POST'});
    showPreview(name, p);
    status('');
  } catch (e) {
    if (win && !win.closed) win.close();
    status(e.message, 'bad');
  } finally { $('#pick').disabled = false; }
};

async function waitForPick() {
  const started = Date.now();
  while (true) {
    const s = await api(`/api/picker/${sid}`);
    if (s.mediaItemsSet) return;
    if (s.timeoutIn === 0 || Date.now() - started > 30*60*1000) throw new Error('Timed out waiting for a selection. Try again.');
    await new Promise(r => setTimeout(r, Math.max(1, s.pollInterval) * 1000));
  }
}

function showPreview(name, p) {
  const el = $('#result'); el.hidden = false;
  const list = (rows, fn) => `<ul class=files>${rows.map(fn).join('')}</ul>`;
  el.innerHTML = `
    <label>Preview for “${esc(name)}”</label>
    <div class=stat><span>Picked in Google Photos</span><b>${p.picked}</b></div>
    <div class=stat><span>Matched by filename</span><b class=ok>${p.byFilename}</b></div>
    <div class=stat><span>Matched by capture time only</span><b class=${p.timeOnly.length?'warn':''}>${p.timeOnly.length}</b></div>
    <div class=stat><span>Not found in Immich</span><b class=${p.unmatched.length?'bad':''}>${p.unmatched.length}</b></div>
    ${p.timeOnly.length ? `<details><summary class=warn>Time-only matches (check these)</summary>${list(p.timeOnly, r=>`<li>${esc(r.filename)} → ${esc(r.immichName)}</li>`)}</details>`:''}
    ${p.unmatched.length ? `<details><summary class=bad>Not found</summary>${list(p.unmatched, r=>`<li>${esc(r.filename)} · ${esc((r.createTime||'').replace('T',' ').slice(0,19))} · ${esc(r.reason)}</li>`)}</details>`:''}
    <div class=row>
      <button id=commit ${p.uniqueAssets? '' : 'disabled'}>Add ${p.uniqueAssets} to “${esc(name)}”</button>
      <button class=secondary id=cancel>Cancel</button>
    </div>`;
  $('#commit').onclick = async () => {
    $('#commit').disabled = true;
    try {
      const r = await api(`/api/picker/${sid}/commit`, {method:'POST', body:{albumName:name}});
      el.innerHTML = `<label class=ok>Done</label>
        <div class=stat><span>Album</span><b>${esc(r.albumName)}${r.created?' (new)':''}</b></div>
        <div class=stat><span>Added</span><b class=ok>${r.added}</b></div>
        <div class=stat><span>Already in album</span><b>${r.alreadyInAlbum}</b></div>
        ${r.failed?`<div class=stat><span>Failed</span><b class=bad>${r.failed}</b></div>`:''}
        <div class=row><button class=secondary onclick="location.reload()">File another album</button></div>`;
      sid = null;
    } catch (e) { status(e.message, 'bad'); $('#commit').disabled = false; }
  };
  $('#cancel').onclick = async () => { await api(`/api/picker/${sid}/cancel`, {method:'POST'}).catch(()=>{}); sid=null; el.hidden = true; };
}
</script>
</html>"""


@app.get("/")
def index():
    tok = current_user()
    if not tok:
        return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                f"<title>Albums to Immich</title><style>{STYLE}</style><main><h1>Google Photos albums → Immich</h1>"
                f"<p class=sub>Sign in with Google to pick photos.</p><a class=btn href='/login'>Sign in with Google</a></main>")
    return INDEX.replace("__STYLE__", STYLE).replace("__EMAIL__", tok["email"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=False)
