"""Map tiles with an on-disk cache, so maps keep working without internet.

Every tile the browser views is cached. An area can also be downloaded ahead of time (bounding box + zoom
range) for fully offline use. Tiles live in /data/tiles/<source>/<z>/<x>/<y>.png."""
import json
import math
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from config import DATA_DIR

TILE_DIR = DATA_DIR / "tiles"
AREAS_FILE = TILE_DIR / "areas.json"
UA = "Waveline-SDR/1.0 (self-hosted receiver; offline tile cache)"
# tile.openstreetmap.org is deliberately not offered: its usage policy doesn't allow third-party apps to proxy
# and bulk-cache tiles, and it answers such requests with an "access blocked" picture.
SOURCES = {
    "topo": {"label": "OpenTopoMap", "url": "https://tile.opentopomap.org/{z}/{x}/{y}.png",
             "attribution": "© OpenStreetMap contributors, SRTM · style © OpenTopoMap (CC-BY-SA)", "max_zoom": 17,
             # volunteer-run: keep bulk downloads small and slow
             "max_tiles": 6000, "delay": 0.25},
}
DEFAULT_SOURCE = "topo"
CUSTOM_MAX_TILES = 100_000


def lonlat_to_tile(lon, lat, z):
    lat = max(-85.0511, min(85.0511, lat))
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return min(n - 1, max(0, x)), min(n - 1, max(0, y))


def tile_range(bbox, z):
    s, w, n, e = bbox
    x0, y0 = lonlat_to_tile(w, n, z)
    x1, y1 = lonlat_to_tile(e, s, z)
    return x0, x1, y0, y1


def count_tiles(bbox, zmin, zmax):
    t = 0
    for z in range(zmin, zmax + 1):
        x0, x1, y0, y1 = tile_range(bbox, z)
        t += (x1 - x0 + 1) * (y1 - y0 + 1)
    return t


class Tiles:
    def __init__(self, hub, cfg):
        self.hub, self.cfg = hub, cfg
        self.job = None
        self.lock = threading.Lock()
        TILE_DIR.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ settings
    def settings(self):
        m = {"source": DEFAULT_SOURCE, "custom_url": "", "offline": False}
        m.update(self.cfg.get("maps") or {})
        if m["source"] not in (*SOURCES, "custom"):
            m["source"] = DEFAULT_SOURCE
        return m

    def source(self):
        m = self.settings()
        if m["source"] == "custom" and m["custom_url"]:
            return "custom", {"label": "Custom", "url": m["custom_url"], "attribution": "custom tile server",
                              "max_zoom": 20, "max_tiles": CUSTOM_MAX_TILES, "delay": 0}
        key = m["source"] if m["source"] in SOURCES else DEFAULT_SOURCE
        return key, SOURCES[key]

    def set(self, values):
        m = self.settings()
        if values.get("source") in (*SOURCES, "custom"):
            m["source"] = values["source"]
        if "custom_url" in values:
            u = str(values["custom_url"] or "").strip()
            if u and not (re.match(r"^https?://", u) and all(p in u for p in ("{z}", "{x}", "{y}"))):
                raise ValueError("Custom tile URL must be http(s) and contain {z}, {x} and {y}")
            m["custom_url"] = u
        if "offline" in values:
            m["offline"] = bool(values["offline"])
        self.cfg.update("maps", m)
        return self.status()

    # ------------------------------------------------------------ serving
    def path(self, src, z, x, y):
        return TILE_DIR / src / str(z) / str(x) / f"{y}.png"

    def get(self, z, x, y):
        """Cached tile bytes, fetching (and caching) it if allowed. None if unavailable."""
        if not (0 <= z <= 22 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
            return None
        key, src = self.source()
        p = self.path(key, z, x, y)
        if p.exists():
            return p.read_bytes()
        if self.settings()["offline"]:
            return None
        return self._fetch(src, key, z, x, y)

    def _fetch(self, src, key, z, x, y):
        url = src["url"].replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y)).replace("{s}", "a")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                ctype = r.headers.get("Content-Type", "")
                data = r.read(2_000_000)
        except (urllib.error.URLError, OSError, ValueError):
            return None
        # only keep real images (never cache an error page)
        if not data or not ctype.startswith("image/") or not data[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1",
                                                                          b"\xff\xd8\xff\xdb", b"RIFF", b"GIF8"):
            return None
        p = self.path(key, z, x, y)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
        return data

    # ------------------------------------------------------------ areas
    def areas(self):
        try:
            return json.loads(AREAS_FILE.read_text())
        except (OSError, ValueError):
            return []

    def _save_areas(self, a):
        AREAS_FILE.write_text(json.dumps(a, indent=1))

    def download(self, name, bbox, zmin, zmax):
        s, w, n, e = (float(v) for v in bbox)
        if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
            raise ValueError("Bad area")
        key, src = self.source()
        zmin, zmax = int(zmin), min(int(zmax), src["max_zoom"])
        if not 0 <= zmin <= zmax:
            raise ValueError("Bad zoom range")
        total = count_tiles((s, w, n, e), zmin, zmax)
        if total > src["max_tiles"]:
            raise ValueError(f"That is {total:,} tiles; the limit for {src['label']} is {src['max_tiles']:,}. "
                             "Pick a smaller area or a lower max zoom.")
        if self.settings()["offline"]:
            raise ValueError("Turn off “offline only” to download")
        with self.lock:
            if self.job and self.job["state"] == "running":
                raise ValueError("A download is already running")
            self.job = {"t": "tiles_job", "state": "running", "name": str(name or "Area")[:60], "source": key,
                        "bbox": [s, w, n, e], "zmin": zmin, "zmax": zmax, "total": total, "done": 0, "fetched": 0,
                        "cached": 0, "failed": 0, "bytes": 0, "started": time.time()}
        threading.Thread(target=self._run, args=(self.job, src), daemon=True, name="tiles").start()
        return self.job

    def cancel(self):
        if self.job and self.job["state"] == "running":
            self.job["state"] = "cancelling"

    def _run(self, job, src):
        last = 0
        key = job["source"]
        for z in range(job["zmin"], job["zmax"] + 1):
            x0, x1, y0, y1 = tile_range(job["bbox"], z)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    if job["state"] != "running":
                        break
                    p = self.path(key, z, x, y)
                    if p.exists():
                        job["cached"] += 1
                        job["bytes"] += p.stat().st_size
                    else:
                        data = None
                        for attempt in range(3):
                            data = self._fetch(src, key, z, x, y)
                            if data:
                                break
                            time.sleep(1 + attempt * 2)
                        if data:
                            job["fetched"] += 1
                            job["bytes"] += len(data)
                        else:
                            job["failed"] += 1
                        if src["delay"]:
                            time.sleep(src["delay"])
                    job["done"] += 1
                    if time.time() - last > 0.5:
                        last = time.time()
                        self.hub.send_json(dict(job))
        job["state"] = "cancelled" if job["state"] != "running" else "done"
        job["ended"] = time.time()
        if job["done"]:
            areas = [a for a in self.areas() if a["name"] != job["name"]]
            areas.append({k: job[k] for k in ("name", "source", "bbox", "zmin", "zmax", "total", "failed", "bytes")}
                         | {"created": time.time(), "complete": job["state"] == "done" and not job["failed"]})
            self._save_areas(areas)
        self.hub.send_json(dict(job))
        self.hub.send_json(self.status())

    def delete_area(self, name):
        areas = self.areas()
        a = next((x for x in areas if x["name"] == name), None)
        if not a:
            raise ValueError("No such area")
        rest = [x for x in areas if x is not a]
        keep = set()  # tiles still needed by other saved areas of the same source
        for o in rest:
            if o["source"] != a["source"]:
                continue
            for z in range(o["zmin"], o["zmax"] + 1):
                x0, x1, y0, y1 = tile_range(o["bbox"], z)
                if z in range(a["zmin"], a["zmax"] + 1):
                    keep.add((z, x0, x1, y0, y1))
        for z in range(a["zmin"], a["zmax"] + 1):
            x0, x1, y0, y1 = tile_range(a["bbox"], z)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    if any(k[0] == z and k[1] <= x <= k[2] and k[3] <= y <= k[4] for k in keep):
                        continue
                    self.path(a["source"], z, x, y).unlink(missing_ok=True)
        self._save_areas(rest)
        return self.status()

    def clear(self):
        for d in TILE_DIR.iterdir():
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
        self._save_areas([])
        return self.status()

    def usage(self):
        n = size = 0
        for p in TILE_DIR.rglob("*.png"):
            try:
                size += p.stat().st_size
                n += 1
            except OSError:
                pass
        return n, size

    def status(self):
        key, src = self.source()
        n, size = self.usage()
        return {"t": "maps", "settings": self.settings(), "source": key, "label": src["label"],
                "attribution": src["attribution"], "max_zoom": src["max_zoom"], "max_tiles": src["max_tiles"],
                "sources": {k: v["label"] for k, v in SOURCES.items()}, "areas": self.areas(),
                "tiles": n, "bytes": size, "job": self.job}
