"""ADS-B mode: hands the dongle to readsb and relays its aircraft.json to the browser."""
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from rtlsdr import RtlSdr, RtlSdrError


def haversine_nm(lat1, lon1, lat2, lon2):
    r = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class AdsbWorker(threading.Thread):
    def __init__(self, hub, cfg):
        super().__init__(daemon=True, name="adsb")
        self.hub, self.cfg = hub, cfg
        self.stop_evt = threading.Event()
        self.proc = None
        self.error = None
        self.trails = {}
        self.rate = deque(maxlen=10)
        self.max_range = 0.0

    def stop(self):
        self.stop_evt.set()

    def command(self, msg):
        pass

    def snapshot(self):
        return {"t": "adsb_status", "error": self.error, "running": self.proc is not None and self.proc.poll() is None}

    def _cmdline(self, outdir):
        exe = shutil.which("readsb") or shutil.which("dump1090-fa") or shutil.which("dump1090")
        if not exe:
            raise FileNotFoundError("readsb not installed in this image")
        st = self.cfg.get("station")
        a = self.cfg.get("adsb")
        radio = self.cfg.get("radio")
        gain = a.get("gain")
        if os.environ.get("RTL_TCP"):
            # samples come from rtl_tcp through our own pump into readsb's stdin
            args = [exe, "--device-type", "ifile", "--ifile", "-", "--iformat", "UC8"]
        else:
            args = [exe, "--device-type", "rtlsdr", "--ppm", str(int(radio.get("ppm", 0))),
                    "--gain", "auto" if gain is None else str(gain)]
        args += ["--write-json", str(outdir), "--write-json-every", "1", "--quiet"]
        if st.get("lat") is not None and st.get("lon") is not None:
            args += ["--lat", str(st["lat"]), "--lon", str(st["lon"])]
        return args

    def run(self):
        outdir = Path(tempfile.mkdtemp(prefix="adsb-"))
        while not self.stop_evt.is_set():
            try:
                args = self._cmdline(outdir)
                tcp = os.environ.get("RTL_TCP")
                sdr = None
                if tcp:
                    sdr = RtlSdr(0)  # -> RtlTcp client
                    a, radio = self.cfg.get("adsb"), self.cfg.get("radio")
                    sdr.set_sample_rate(2_400_000)
                    sdr.set_ppm(int(radio.get("ppm", 0)))
                    sdr.set_gain(49.6 if a.get("gain") is None else a.get("gain"))
                    sdr.set_center_freq(1_090_000_000)
                self.log = open(outdir / "readsb.log", "w")
                self.proc = subprocess.Popen(args, stdout=self.log, stderr=subprocess.STDOUT,
                                             stdin=subprocess.PIPE if tcp else None)
                if sdr:
                    threading.Thread(target=self._pump, args=(sdr, self.proc), daemon=True).start()
                self.error = None
                self.hub.send_json(self.snapshot())
                self._poll(outdir)
            except RtlSdrError as e:
                self.error = str(e)
                self.hub.send_json(self.snapshot())
            except FileNotFoundError as e:
                self.error = str(e)
                self.hub.send_json(self.snapshot())
                self.stop_evt.wait(5)
            finally:
                self._kill()
            if not self.stop_evt.is_set():
                self.stop_evt.wait(3)
        shutil.rmtree(outdir, ignore_errors=True)

    def _pump(self, sdr, proc):
        """rtl_tcp -> readsb stdin. Ends when either side goes away."""
        try:
            while not self.stop_evt.is_set() and proc.poll() is None:
                proc.stdin.write(sdr.read_raw(262144))
        except (RtlSdrError, OSError, ValueError) as e:
            self.error = f"ADS-B: {e}"
            self.hub.send_json(self.snapshot())
        finally:
            sdr.close()
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        self.proc = None
        if getattr(self, "log", None):
            self.log.close()
            self.log = None

    def _poll(self, outdir):
        f = outdir / "aircraft.json"
        last_msgs = None
        while not self.stop_evt.is_set():
            if self.proc.poll() is not None:
                self.log.flush()
                err = [ln for ln in (outdir / "readsb.log").read_text(errors="replace").splitlines() if ln.strip()]
                fatal = [ln for ln in err if "FATAL" in ln or "failed" in ln.lower()]
                msg = (fatal or err or [f"readsb exited ({self.proc.returncode})"])[0]
                self.error = f"ADS-B decoder: {msg.split('] ')[-1]} - retrying"
                self.hub.send_json(self.snapshot())
                return
            try:
                data = json.loads(f.read_text())
            except (OSError, ValueError):
                self.stop_evt.wait(0.5)
                continue
            now = data.get("now", time.time())
            msgs = data.get("messages", 0)
            if last_msgs is not None:
                self.rate.append(max(0, msgs - last_msgs))
            last_msgs = msgs
            st = self.cfg.get("station")
            planes = []
            for a in data.get("aircraft", []):
                if a.get("seen", 99) > 60:
                    continue
                hexid = a.get("hex", "").lstrip("~")
                p = {
                    "hex": hexid,
                    "flight": (a.get("flight") or "").strip(),
                    "alt": a.get("alt_baro", a.get("alt_geom")),
                    "gs": a.get("gs"),
                    "track": a.get("track"),
                    "vr": a.get("baro_rate", a.get("geom_rate")),
                    "squawk": a.get("squawk"),
                    "lat": a.get("lat"),
                    "lon": a.get("lon"),
                    "rssi": a.get("rssi"),
                    "seen": a.get("seen"),
                    "cat": a.get("category"),
                    "msgs": a.get("messages"),
                }
                if p["lat"] is not None and a.get("seen_pos", 99) < 60:
                    tr = self.trails.setdefault(hexid, deque(maxlen=60))
                    pt = (round(p["lat"], 5), round(p["lon"], 5))
                    if not tr or tr[-1] != pt:
                        tr.append(pt)
                    p["trail"] = list(tr)
                    if st.get("lat") is not None:
                        d = haversine_nm(st["lat"], st["lon"], p["lat"], p["lon"])
                        p["dist"] = round(d, 1)
                        self.max_range = max(self.max_range, d)
                planes.append(p)
            alive = {p["hex"] for p in planes}
            for k in list(self.trails):
                if k not in alive:
                    del self.trails[k]
            self.hub.send_json({
                "t": "adsb",
                "now": now,
                "aircraft": planes,
                "rate": round(sum(self.rate) / max(1, len(self.rate)), 1),
                "max_range": round(self.max_range, 1),
                "station": st,
            })
            self.stop_evt.wait(1.0)
