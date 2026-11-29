"""Web server: static UI, a single WebSocket for control/stream, REST for recordings."""
import asyncio
import csv
import io
import json
import logging
import os
import re
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

import tls
from adsb import AdsbWorker
from auth import COOKIE, SESSION_DAYS, Auth, AuthMiddleware, cookie_from_scope
from config import REC_DIR, Config
from data import IMG_DIR, DataWorker, load_nodes, save_nodes
from tiles import Tiles
from offline import AUDIO_KINDS, IQ_DIR, KINDS, OUT_DIR, Jobs, safe_iq
from gps import GpsWorker
from radio import RadioWorker

log = logging.getLogger("sdr")
STATIC = Path(__file__).parent / "static"
WORKERS = {"radio": RadioWorker, "adsb": AdsbWorker, "gps": GpsWorker, "data": DataWorker}


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.q = asyncio.Queue(maxsize=96)


class Hub:
    """Owns the one worker allowed to use the dongle and fans its output out to clients."""

    def __init__(self):
        self.cfg = Config()
        self.clients = set()
        self.loop = None
        self.mode = None
        self.worker = None
        self.lock = threading.Lock()
        self.last = {}  # last json message per type, replayed to new clients

    # --- called from worker threads
    def _push(self, item):
        for c in list(self.clients):
            try:
                c.q.put_nowait(item)
            except asyncio.QueueFull:
                pass  # slow client: drop frame

    def send_bytes(self, b):
        if self.loop and self.clients:
            self.loop.call_soon_threadsafe(self._push, b)

    def send_json(self, obj):
        txt = json.dumps(obj, default=str)
        if obj.get("t") in ("radio", "scan", "adsb_status", "gps_status", "gps", "gnss", "adsb", "survey_begin"):
            self.last[obj["t"]] = txt
        if self.loop:
            self.loop.call_soon_threadsafe(self._push, txt)

    # --- mode switching
    def set_mode(self, mode):
        if mode not in WORKERS:
            return
        with self.lock:
            if mode == self.mode and self.worker and self.worker.is_alive():
                return
            if self.worker:
                self.worker.stop()
                self.worker.join(timeout=10)
            for k in ("adsb", "gps", "gnss", "adsb_status", "gps_status", "data_status"):
                self.last.pop(k, None)
            self.mode = mode
            self.worker = WORKERS[mode](self, self.cfg)
            self.worker.start()
        self.send_json({"t": "mode", "mode": mode})

    def hello(self):
        msgs = [json.dumps({"t": "mode", "mode": self.mode}),
                json.dumps({"t": "config", "bookmarks": self.cfg.get("bookmarks"),
                            "scanner": self.cfg.get("scanner"), "station": self.cfg.get("station"),
                            "adsb": self.cfg.get("adsb"), "gps": self.cfg.get("gps")})]
        msgs.append(json.dumps(self.lists_msg(), default=str))
        msgs.append(json.dumps(self.tiles.status(), default=str))
        msgs.append(json.dumps({"t": "account", **AUTH.info(), "tls": tls.CONTEXT is not None}))
        if not isinstance(self.worker, DataWorker):
            msgs.append(json.dumps({"t": "mesh_nodes", "list": list(load_nodes().values())}, default=str))
        if self.worker:
            msgs.append(json.dumps(self.worker.snapshot(), default=str))
            for m in getattr(self.worker, "hello_extra", lambda: [])():
                msgs.append(json.dumps(m, default=str))
        msgs += [v for k, v in self.last.items() if k != "radio"]
        return msgs

    # --- saved channel lists
    ITEM_KEYS = ("freq", "mode", "bw", "name", "band", "snr", "peak", "hits", "first", "last", "width")

    def lists_msg(self):
        return {"t": "lists", "lists": self.cfg.get("lists")}

    def lists_action(self, msg):
        a = msg.get("action")
        lists = self.cfg.get("lists")
        name = str(msg.get("name") or "").strip()[:80]
        sv = getattr(self.worker, "survey", None)
        if a == "save":
            if not name:
                raise ValueError("Give the list a name")
            if msg.get("source") == "run":
                items = sv.run_list() if sv else []
            else:
                items = sv.channels() if sv else self.cfg.get("channels")
                if msg.get("band"):
                    items = [c for c in items if c.get("band") == msg["band"]]
            if not items:
                self.send_json({"t": "toast", "msg": "Nothing to save yet"})
                return
            items = [{k: c[k] for k in self.ITEM_KEYS if k in c} for c in items]
            entry = {"name": name, "created": time.time(), "items": items, "note": str(msg.get("note") or "")[:200]}
            lists = [x for x in lists if x["name"] != name] + [entry]
            self.cfg.update("lists", lists)
            self.send_json({"t": "toast", "msg": f"Saved list “{name}” ({len(items)} channels)"})
        elif a == "delete":
            self.cfg.update("lists", [x for x in lists if x["name"] != name])
        elif a == "load":
            src = next((x for x in lists if x["name"] == name), None)
            if not src:
                raise ValueError("No such list")
            replace = bool(msg.get("replace"))
            if sv and self.mode == "radio":
                self.worker.command({"t": "survey", "action": "load", "items": src["items"], "replace": replace})
            else:
                cur = {} if replace else {int(c["freq"]): c for c in self.cfg.get("channels")}
                cur.update({int(c["freq"]): dict(c) for c in src["items"]})
                self.cfg.update("channels", sorted(cur.values(), key=lambda c: c["freq"]))
                self.send_json({"t": "channels", "list": self.cfg.get("channels")})
            self.send_json({"t": "toast", "msg": f"Loaded “{name}” into the channel list"})
        self.send_json(self.lists_msg())

    def handle(self, msg):
        t = msg.get("t")
        if t == "mode":
            threading.Thread(target=self.set_mode, args=(msg.get("mode"),), daemon=True).start()
        elif t == "bookmarks":
            self.cfg.update("bookmarks", list(msg.get("list", [])))
            self.send_json({"t": "config", "bookmarks": self.cfg.get("bookmarks")})
        elif t == "station":
            lat, lon = msg.get("lat"), msg.get("lon")
            self.cfg.update("station", {"lat": None if lat in ("", None) else float(lat),
                                        "lon": None if lon in ("", None) else float(lon)})
            self.send_json({"t": "config", "station": self.cfg.get("station")})
        elif t == "lists":
            self.lists_action(msg)
        elif t == "mesh_key" and not isinstance(self.worker, DataWorker):
            # manage Meshtastic keys even when the Data decoder isn't running
            dm = self.cfg.get("data")
            m = dm.get("mesh") or {}
            chans = [c for c in m.get("channels", []) if c["name"] != msg.get("name")]
            if msg.get("action") == "add":
                import mesh as _mesh
                _mesh.parse_key(msg.get("key"))
                chans.append({"name": str(msg.get("name") or "").strip()[:32], "key": str(msg["key"]).strip()})
            m["channels"] = chans
            self.cfg.update("data", {"mesh": m})
            self.send_json({"t": "toast", "msg": "Meshtastic keys updated"})
        elif t == "mesh_nodes_clear" and not isinstance(self.worker, DataWorker):
            save_nodes({})
            self.send_json({"t": "mesh_nodes", "list": []})
        elif t == "job_start":
            self.jobs.start(msg.get("file"), msg.get("kind"), msg.get("opts") or {})
        elif t == "adsb_set":
            self.cfg.update("adsb", {"gain": msg.get("gain")})
            if self.mode == "adsb":  # restart readsb with new gain
                def restart():
                    self.mode = None
                    self.set_mode("adsb")
                threading.Thread(target=restart, daemon=True).start()
        elif self.worker:
            self.worker.command(msg)


AUTH = Auth()
hub = Hub()
hub.jobs = Jobs(hub, hub.cfg)
hub.tiles = Tiles(hub, hub.cfg)
app = FastAPI(title="Waveline SDR", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(AuthMiddleware, auth=AUTH)


# ---------------------------------------------------------------- login / account
@app.get("/login")
def login_page():
    return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-cache"})


@app.post("/api/login")
async def api_login(request: Request, body: dict = Body(...)):
    ip = request.client.host if request.client else "?"
    wait = AUTH.blocked(ip)
    if wait:
        raise HTTPException(429, f"Too many attempts. Try again in {wait // 60 + 1} min.")
    if not AUTH.check_password(body.get("user"), body.get("password")):
        AUTH.failed(ip)
        await asyncio.sleep(1)
        raise HTTPException(401, "Wrong username or password")
    AUTH.succeeded(ip)
    resp = JSONResponse({"ok": True, "default": AUTH.info()["default"]})
    resp.set_cookie(COOKIE, AUTH.new_session(), max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https", path="/")
    return resp


@app.post("/api/logout")
def api_logout(request: Request):
    AUTH.end_session(cookie_from_scope(request.scope))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
def api_me():
    return AUTH.info()


@app.post("/api/account")
def api_account(request: Request, body: dict = Body(...)):
    try:
        AUTH.change(body.get("current"), body.get("user"), body.get("password"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if body.get("password"):
        AUTH.end_all(keep=cookie_from_scope(request.scope))  # sign out every other browser
    hub.send_json({"t": "account", **AUTH.info(), "tls": tls.CONTEXT is not None})
    return AUTH.info()


# ---------------------------------------------------------------- HTTPS certificate
@app.get("/api/tls")
def api_tls():
    return tls.info()


@app.post("/api/tls")
def api_tls_install(body: dict = Body(...)):
    try:
        tls.install(str(body.get("cert") or ""), str(body.get("key") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return tls.info()


@app.post("/api/tls/reset")
def api_tls_reset():
    tls.reset()
    return tls.info()


# ---------------------------------------------------------------- maps
@app.get("/api/tiles/{z}/{x}/{y}.png")
def api_tile(z: int, x: int, y: int):
    data = hub.tiles.get(z, x, y)
    if data is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/maps")
def api_maps():
    return hub.tiles.status()


@app.post("/api/maps")
def api_maps_set(body: dict = Body(...)):
    try:
        st = hub.tiles.set(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    hub.send_json(st)
    return st


@app.post("/api/maps/download")
def api_maps_download(body: dict = Body(...)):
    try:
        job = hub.tiles.download(body.get("name"), body.get("bbox") or [], body.get("zmin", 0), body.get("zmax", 14))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    hub.send_json(dict(job))
    return job


@app.get("/api/maps/estimate")
def api_maps_estimate(s: float, w: float, n: float, e: float, zmin: int, zmax: int):
    from tiles import count_tiles
    _, src = hub.tiles.source()
    zmax = min(zmax, src["max_zoom"])
    return {"tiles": count_tiles((s, w, n, e), zmin, zmax), "max_tiles": src["max_tiles"], "zmax": zmax}


@app.post("/api/maps/cancel")
def api_maps_cancel():
    hub.tiles.cancel()
    return {"ok": True}


@app.post("/api/maps/area/delete")
def api_maps_area_delete(body: dict = Body(...)):
    try:
        st = hub.tiles.delete_area(str(body.get("name") or ""))
    except ValueError as e:
        raise HTTPException(404, str(e))
    hub.send_json(st)
    return st


@app.post("/api/maps/clear")
def api_maps_clear():
    st = hub.tiles.clear()
    hub.send_json(st)
    return st


@app.get("/api/mesh/nodes")
def api_mesh_nodes():
    w = hub.worker
    return list((w.nodes if isinstance(w, DataWorker) else load_nodes()).values())


@app.on_event("startup")
async def startup():
    hub.loop = asyncio.get_running_loop()
    hub.set_mode(os.environ.get("START_MODE", "radio"))


@app.on_event("shutdown")
def shutdown():
    if hub.worker:
        hub.worker.stop()
        hub.worker.join(timeout=5)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    c = Client(ws)
    for m in hub.hello():
        await ws.send_text(m)
    hub.clients.add(c)

    async def sender():
        while True:
            item = await c.q.get()
            if isinstance(item, bytes):
                await ws.send_bytes(item)
            else:
                await ws.send_text(item)

    task = asyncio.create_task(sender())
    try:
        while True:
            txt = await ws.receive_text()
            try:
                hub.handle(json.loads(txt))
            except (ValueError, TypeError) as e:
                await ws.send_text(json.dumps({"t": "toast", "msg": str(e)}))
    except WebSocketDisconnect:
        pass
    finally:
        hub.clients.discard(c)
        task.cancel()


def _safe(name):
    p = (REC_DIR / name).resolve()
    if p.parent != REC_DIR.resolve() or not p.suffix == ".wav":
        raise HTTPException(400, "bad name")
    if not p.exists():
        raise HTTPException(404, "not found")
    return p


@app.get("/api/recordings")
def recordings():
    out = []
    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return 0
    for p in sorted(REC_DIR.glob("*.wav"), key=mtime, reverse=True):
        try:
            st = p.stat()
        except OSError:  # deleted while we were listing
            continue
        try:
            with wave.open(str(p)) as w:
                dur = w.getnframes() / float(w.getframerate())
        except (wave.Error, EOFError, OSError):
            dur = None
        an = {}
        side = p.with_suffix(".json")
        if side.exists():
            try:
                an = json.loads(side.read_text()).get("analysis") or {}
            except (OSError, ValueError):
                pass
        out.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime, "duration": dur,
                    "type": an.get("type"), "type_label": an.get("label"), "suggest": an.get("suggest"),
                    "recording": p.name in _active_files()})
    return {"files": out, "kinds": AUDIO_KINDS}


def _active_files():
    """Files the radio is writing right now (never delete those)."""
    w = hub.worker
    names = set()
    rec, iqr = getattr(w, "rec", None), getattr(w, "iqrec", None)
    if rec is not None and rec.active:
        names.add(rec.name)
    if iqr is not None and iqr.active and iqr.path:
        names.add(iqr.path.name)
    return names


@app.get("/api/recordings/{name}/meta")
def recording_meta(name: str):
    p = _safe(name)
    meta = {}
    side = p.with_suffix(".json")
    if side.exists():
        try:
            meta = json.loads(side.read_text())
        except (OSError, ValueError):
            meta = {}
    m = re.match(r"^(\d{8}-\d{6})_([\d.]+)MHz_(\w+)\.wav$", p.name)
    try:
        with wave.open(str(p)) as w:
            meta.update(rate=w.getframerate(), duration=round(w.getnframes() / float(w.getframerate()), 1))
    except (wave.Error, EOFError, OSError):
        pass
    if m:
        meta.update(freq=int(float(m[2]) * 1e6), mode=m[3])
    meta["start"] = p.stat().st_mtime - (meta.get("duration") or 0)
    meta["kind"] = "audio"
    return meta


def _bulk_delete(folder, pattern, body, extra):
    names = body.get("names") or []
    files = sorted(folder.glob(pattern)) if body.get("all") else [folder / n for n in names]
    active = _active_files()
    deleted, skipped = 0, []
    for p in files:
        p = p.resolve()
        if p.parent != folder.resolve() or not p.match(pattern) or not p.exists():
            continue
        if p.name in active:
            skipped.append(p.name)
            continue
        p.unlink()
        extra(p)
        deleted += 1
    return {"deleted": deleted, "skipped": skipped}


@app.post("/api/recordings/delete")
def recordings_bulk_delete(body: dict = Body(...)):
    def extra(p):
        p.with_suffix(".json").unlink(missing_ok=True)
        for d in OUT_DIR.glob(p.stem + "_*"):
            d.unlink(missing_ok=True)
    return _bulk_delete(REC_DIR, "*.wav", body, extra)


@app.post("/api/iq/delete")
def iq_bulk_delete(body: dict = Body(...)):
    def extra(p):
        p.with_suffix(".json").unlink(missing_ok=True)
        for d in OUT_DIR.glob(p.stem + "_*"):
            d.unlink(missing_ok=True)
    return _bulk_delete(IQ_DIR, "*.cs16", body, extra)


@app.get("/api/recordings/{name}")
def get_recording(name: str, download: int = 0):
    p = _safe(name)
    return FileResponse(p, media_type="audio/wav", filename=p.name if download else None)


@app.get("/api/iq")
def iq_list():
    out = []
    if IQ_DIR.exists():
        for p in sorted(IQ_DIR.glob("*.cs16"), key=lambda p: p.stat().st_mtime, reverse=True)[:500]:
            try:
                meta = json.loads(p.with_suffix(".json").read_text())
            except (OSError, ValueError):
                meta = {}
            an = meta.get("analysis") or {}
            out.append({"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime,
                        "freq": meta.get("freq"), "mode": meta.get("mode"), "duration": meta.get("duration"),
                        "source": meta.get("source"), "label": meta.get("name"),
                        "type": an.get("type"), "type_label": an.get("label"), "suggest": an.get("suggest"),
                        "recording": not meta.get("end")})
    return {"files": out, "kinds": KINDS}


@app.get("/api/spectrogram/{kind}/{name}")
def spectrogram(kind: str, name: str):
    from offline import safe_audio, spectrogram_png
    try:
        p = safe_iq(name) if kind == "iq" else safe_audio(name)
    except ValueError:
        raise HTTPException(404, "not found")
    if p.name in _active_files():
        raise HTTPException(409, "still recording")
    return FileResponse(spectrogram_png(p, kind), media_type="image/png")


@app.get("/api/iq/out/{name}")
def iq_out(name: str):
    p = (OUT_DIR / name).resolve()
    if p.parent != OUT_DIR.resolve() or not p.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(p)


@app.get("/api/iq/{name}/meta")
def iq_meta(name: str):
    try:
        p = safe_iq(name)
    except ValueError:
        raise HTTPException(404, "not found")
    try:
        return json.loads(p.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}


@app.get("/api/iq/{name}")
def iq_get(name: str):
    try:
        p = safe_iq(name)
    except ValueError:
        raise HTTPException(404, "not found")
    return FileResponse(p, media_type="application/octet-stream", filename=p.name)


@app.delete("/api/iq/{name}")
def iq_delete(name: str):
    try:
        p = safe_iq(name)
    except ValueError:
        raise HTTPException(404, "not found")
    if p.name in _active_files():
        raise HTTPException(409, "still recording")
    p.unlink()
    p.with_suffix(".json").unlink(missing_ok=True)
    for d in OUT_DIR.glob(p.stem + "_*"):
        d.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/images")
def images():
    out = []
    if IMG_DIR.exists():
        for p in sorted(IMG_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:200]:
            out.append({"name": p.name, "url": f"/api/images/{p.name}", "mtime": p.stat().st_mtime})
    return out


@app.get("/api/images/{path:path}")
def get_image(path: str):
    p = (IMG_DIR / path).resolve()
    if not str(p).startswith(str(IMG_DIR.resolve())) or not p.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(p)


@app.delete("/api/images/{name}")
def delete_image(name: str):
    p = (IMG_DIR / name).resolve()
    if p.parent != IMG_DIR.resolve() or not p.is_file():
        raise HTTPException(404, "not found")
    p.unlink()
    return {"ok": True}


@app.get("/api/lists/{name}")
def export_list(name: str, fmt: str = "csv"):
    lst = next((x for x in hub.cfg.get("lists") if x["name"] == name), None)
    if not lst:
        raise HTTPException(404, "not found")
    safe = "".join(ch if ch.isalnum() or ch in "-_ " else "_" for ch in name).strip() or "list"
    if fmt == "json":
        return Response(json.dumps(lst, indent=2), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.json"'})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["frequency_mhz", "mode", "bandwidth_hz", "name", "band", "snr_db", "peak_snr_db", "hits",
                "first_seen", "last_seen"])
    iso = lambda t: datetime.fromtimestamp(t).isoformat(timespec="seconds") if t else ""
    for c in lst["items"]:
        w.writerow([f'{c["freq"] / 1e6:.6f}', c.get("mode", ""), c.get("bw", ""), c.get("name", ""),
                    c.get("band", ""), c.get("snr", ""), c.get("peak", ""), c.get("hits", ""),
                    iso(c.get("first")), iso(c.get("last"))])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})


@app.delete("/api/recordings/{name}")
def delete_recording(name: str):
    p = _safe(name)
    if p.name in _active_files():
        raise HTTPException(409, "still recording")
    p.unlink()
    p.with_suffix(".json").unlink(missing_ok=True)
    for d in OUT_DIR.glob(p.stem + "_*"):
        d.unlink(missing_ok=True)
    return {"ok": True}


class NoCacheStatic(StaticFiles):
    """Make browsers re-check the UI files on every load (cheap: unchanged files come back 304),
    so an updated app.js/style.css is always picked up instead of a stale cached copy."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", NoCacheStatic(directory=STATIC, html=True), name="static")
