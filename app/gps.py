"""GPS L1 C/A satellite acquisition (parallel code-phase search, FFT based).

Needs an active GPS antenna (enable bias-tee on RTL-SDR Blog v3/v4 dongles). This finds which
satellites are visible with their Doppler and code phase; a position fix would additionally need
tracking loops and navigation-message decoding, which is out of scope here.
"""
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
from scipy import fft as sfft

from rtlsdr import RtlSdr, RtlSdrError

L1 = 1_575_420_000
FS = 2_048_000
MS = 2048  # samples per code period
N_MS = 10  # non-coherent integration (ms)
DOPPLERS = np.arange(-7000, 7001, 500)
THRESHOLD = 2.0

_G2 = {1: (2, 6), 2: (3, 7), 3: (4, 8), 4: (5, 9), 5: (1, 9), 6: (2, 10), 7: (1, 8), 8: (2, 9),
       9: (3, 10), 10: (2, 3), 11: (3, 4), 12: (5, 6), 13: (6, 7), 14: (7, 8), 15: (8, 9),
       16: (9, 10), 17: (1, 4), 18: (2, 5), 19: (3, 6), 20: (4, 7), 21: (5, 8), 22: (6, 9),
       23: (1, 3), 24: (4, 6), 25: (5, 7), 26: (6, 8), 27: (7, 9), 28: (8, 10), 29: (1, 6),
       30: (2, 7), 31: (3, 8), 32: (4, 9)}


def ca_code(prn):
    g1 = [1] * 10
    g2 = [1] * 10
    s1, s2 = _G2[prn]
    out = np.zeros(1023, dtype=np.int8)
    for i in range(1023):
        out[i] = g1[9] ^ g2[s1 - 1] ^ g2[s2 - 1]
        f1 = g1[2] ^ g1[9]
        f2 = g2[1] ^ g2[2] ^ g2[5] ^ g2[7] ^ g2[8] ^ g2[9]
        g1 = [f1] + g1[:9]
        g2 = [f2] + g2[:9]
    return out


def _code_ffts():
    idx = (np.arange(MS) * 1.023e6 / FS).astype(int) % 1023
    codes = np.array([1 - 2 * ca_code(p)[idx] for p in range(1, 33)], dtype=np.float32)
    return np.conj(sfft.fft(codes.astype(np.complex64), axis=1))


def acquire(sig, code_f):
    """sig: complex64, len >= N_MS*MS. Returns list of per-PRN results."""
    sig = sig[: N_MS * MS]
    t = np.arange(len(sig)) / FS
    best = np.zeros((32,), np.float32)
    best_d = np.zeros(32)
    best_row = np.zeros((32, MS), np.float32)
    for fd in DOPPLERS:
        x = (sig * np.exp(-2j * np.pi * fd * t).astype(np.complex64)).reshape(N_MS, MS)
        X = sfft.fft(x, axis=1, workers=-1)
        corr = sfft.ifft(X[None, :, :] * code_f[:, None, :], axis=2, workers=-1)
        pw = np.sum(corr.real ** 2 + corr.imag ** 2, axis=1)  # (32, MS)
        pk = pw.max(axis=1)
        upd = pk > best
        best[upd] = pk[upd]
        best_d[upd] = fd
        best_row[upd] = pw[upd]
    res = []
    for i in range(32):
        row = best_row[i]
        k = int(np.argmax(row))
        mask = np.ones(MS, bool)
        mask[(np.arange(k - 3, k + 4)) % MS] = False
        second = float(row[mask].max()) + 1e-12
        metric = float(row[k] / second)
        res.append({
            "prn": i + 1,
            "metric": round(metric, 2),
            "doppler": int(best_d[i]),
            "code_phase": round(k * 1023 / MS, 1),
            "snr": round(float(10 * np.log10(row[k] / (np.mean(row[mask]) + 1e-12))), 1),
            "detected": bool(metric >= THRESHOLD),
        })
    return res


_ARM = platform.machine().lower() in ("aarch64", "arm64", "armv7l")
RX_RATE = int(os.environ.get("GPS_RATE", 1_200_000 if _ARM else 2_048_000))
RX_CHANNELS = int(os.environ.get("GPS_CHANNELS", 6 if _ARM else 8))
CONF = Path(__file__).parent / "gnss-sdr.conf"

_RE_TRACK = re.compile(r"Tracking of GPS L1 C/A signal started on channel (\d+) for satellite GPS PRN (\d+)")
_RE_LOSS = re.compile(r"Loss of lock in channel (\d+)")
_RE_NAV = re.compile(r"NAV message received in channel (\d+): subframe (\d+) from satellite GPS PRN (\d+).*?CN0=([\d.]+)")
_RE_POS = re.compile(r"(?:Position|position fix) at (.+?) UTC(?: using (\d+) observations)? is Lat = ([-\d.]+) \[deg\], "
                     r"Long = ([-\d.]+) \[deg\], Height\s*=\s*([-\d.]+)")


def _nmea_ok(line):
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].partition("*")
    x = 0
    for ch in body:
        x ^= ord(ch)
    return cs[:2].upper() == f"{x:02X}"


class GnssReceiver:
    """Runs GNSS-SDR (full software GPS receiver) fed through a FIFO, and parses its output."""

    def __init__(self, w):
        self.w = w
        self.chan = {}  # channel -> {prn, since, cn0, subframes}
        self.fix = None
        self.first_fix = None
        self.sky = {}
        self.gga = {}
        self.t0 = time.time()
        self.proc = None
        self.dropped = 0
        self.bytes = 0
        self._rt = []
        self.log = []

    # ------------------------------------------------------------- lifecycle
    def run(self):
        w = self.w
        out = Path(tempfile.mkdtemp(prefix="gnss-"))
        fifo = out / "iq.fifo"
        os.mkfifo(fifo)
        conf = out / "rx.conf"
        txt = CONF.read_text()
        for k, v in {"@FIFO@": str(fifo), "@SAMPLE_TYPE@": "ibyte", "@OUT@": str(out), "@RATE@": str(RX_RATE),
                     "@DOPPLER_MAX@": "10000"}.items():
            txt = txt.replace(k, v)
        txt = txt.replace("Channels_1C.count=8", f"Channels_1C.count={RX_CHANNELS}")
        conf.write_text(txt)
        sdr = None
        try:
            sdr = RtlSdr(0)
            g = w.cfg.get("gps")
            sdr.set_sample_rate(RX_RATE)
            sdr.set_ppm(int(w.cfg.get("radio").get("ppm", 0)))
            sdr.set_gain(g.get("gain"))
            sdr.set_bias_tee(bool(g.get("biast")))
            sdr.set_center_freq(L1)
            w.error = None
            w.hub.send_json(w.snapshot())
            self.proc = subprocess.Popen(
                ["gnss-sdr", f"--config_file={conf}", f"--log_dir={out}", "--minloglevel=2"],
                cwd=out, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            threading.Thread(target=self._read_stdout, daemon=True).start()
            pump = threading.Thread(target=self._pump, args=(sdr, fifo), daemon=True)
            pump.start()
            nmea_pos = 0
            while not w.stop_evt.is_set() and not w.restart:
                while w.cmds:
                    c = w.cmds.pop(0)
                    if "gain" in c:
                        sdr.set_gain(c["gain"])
                    if "biast" in c:
                        sdr.set_bias_tee(bool(c["biast"]))
                if self.proc.poll() is not None:
                    tail = [ln for ln in self.log[-8:] if ln.strip()]
                    raise RtlSdrError("GPS receiver stopped: " + (tail[-1] if tail else f"exit {self.proc.returncode}"))
                nmea_pos = self._read_nmea(out, nmea_pos)
                w.hub.send_json(self.state())
                w.stop_evt.wait(1.0)
        except (RtlSdrError, OSError) as e:
            w.error = str(e)
            w.hub.send_json(w.snapshot())
            w.stop_evt.wait(3)
        finally:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            if sdr:
                try:
                    sdr.set_bias_tee(False)
                except Exception:
                    pass
                sdr.close()
            shutil.rmtree(out, ignore_errors=True)

    def _pump(self, sdr, fifo):
        """dongle -> FIFO, converting offset-binary uint8 to signed int8 (GNSS-SDR 'ibyte')."""
        fd = None
        try:
            while fd is None:
                if self.w.stop_evt.is_set() or self.proc.poll() is not None:
                    return
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                except OSError:  # ENXIO: reader not open yet
                    time.sleep(0.2)
            os.set_blocking(fd, True)
            sdr.flush()
            while not self.w.stop_evt.is_set() and not self.w.restart:
                raw = np.frombuffer(sdr.read_raw(131072), dtype=np.uint8) ^ 0x80
                os.write(fd, raw.tobytes())
                self.bytes += len(raw)
                self.dropped = getattr(sdr, "dropped", 0)
        except (RtlSdrError, OSError) as e:
            if not self.w.stop_evt.is_set():
                self.w.error = f"GPS sample stream: {e}"
        finally:
            if fd is not None:
                os.close(fd)

    # ------------------------------------------------------------- parsing
    def _read_stdout(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            self.log.append(line)
            del self.log[:-50]
            now = time.time()
            m = _RE_TRACK.search(line)
            if m:
                self.chan[int(m[1])] = {"prn": int(m[2]), "since": now, "cn0": None, "sub": []}
                continue
            m = _RE_LOSS.search(line)
            if m:
                self.chan.pop(int(m[1]), None)
                continue
            m = _RE_NAV.search(line)
            if m:
                c = self.chan.setdefault(int(m[1]), {"prn": int(m[3]), "since": now, "cn0": None, "sub": []})
                c["cn0"] = float(m[4])
                c["sub"] = (c["sub"] + [int(m[2])])[-5:]
                c["last_nav"] = now
                continue
            m = _RE_POS.search(line)
            if m:
                self.fix = {"time": m[1], "n": int(m[2]) if m[2] else None, "lat": float(m[3]),
                            "lon": float(m[4]), "alt": float(m[5]), "at": now}
                if self.first_fix is None:
                    self.first_fix = now - self.t0

    def _read_nmea(self, out, pos):
        files = list(out.glob("*.nmea"))
        if not files:
            return pos
        try:
            with open(files[0], "r", errors="replace") as f:
                f.seek(pos)
                data = f.read()
                pos = f.tell()
        except OSError:
            return pos
        gsv = {}
        for line in data.splitlines():
            line = line.strip()
            if not _nmea_ok(line):
                continue
            p = line[1:].split("*")[0].split(",")
            kind = p[0][2:]
            if kind == "GGA" and len(p) > 9:
                self.gga = {"quality": int(p[6] or 0), "used": int(p[7] or 0),
                            "hdop": float(p[8]) if p[8] else None}
            elif kind == "GSV" and len(p) > 4:
                for i in range(4, len(p) - 3, 4):
                    if p[i]:
                        gsv[int(p[i])] = {"el": int(p[i + 1] or 0), "az": int(p[i + 2] or 0),
                                          "snr": int(p[i + 3]) if p[i + 3] else None}
        if gsv:
            self.sky = gsv
        return pos

    def state(self):
        now = time.time()
        chans = [dict(ch=k, prn=v["prn"], cn0=v["cn0"], secs=round(now - v["since"]), sub=v["sub"])
                 for k, v in sorted(self.chan.items())]
        fresh_fix = self.fix if self.fix and now - self.fix["at"] < 5 else None
        if fresh_fix:
            status = "fix"
        elif chans:
            status = "tracking"
        else:
            status = "searching"
        up = now - self.t0
        # throughput over the last ~10 s (FIFO writes block when GNSS-SDR can't keep up)
        self._rt.append((now, self.bytes))
        self._rt = [x for x in self._rt if now - x[0] <= 10.5]
        (t_a, b_a), (t_b, b_b) = self._rt[0], self._rt[-1]
        realtime = (b_b - b_a) / 2 / (t_b - t_a) / RX_RATE if t_b - t_a > 3 else 1.0
        return {
            "t": "gnss", "engine": "fix", "status": status, "uptime": round(up),
            "channels": chans, "fix": self.fix, "fix_fresh": bool(fresh_fix),
            "first_fix": round(self.first_fix) if self.first_fix else None,
            "gga": self.gga, "sky": [dict(prn=k, **v) for k, v in self.sky.items()],
            "dropped": self.dropped, "realtime": round(realtime, 2), "rate": RX_RATE,
            "log": self.log[-1] if self.log else "",
        }


class GpsWorker(threading.Thread):
    def __init__(self, hub, cfg):
        super().__init__(daemon=True, name="gps")
        self.hub, self.cfg = hub, cfg
        self.stop_evt = threading.Event()
        self.error = None
        self.last_seen = {}
        self.cmds = []
        self.restart = False

    def stop(self):
        self.stop_evt.set()

    def command(self, msg):
        if msg.get("t") == "gps_set":
            vals = {k: msg[k] for k in ("biast", "gain", "engine") if k in msg}
            old = self.cfg.get("gps").get("engine", "fix")
            self.cfg.update("gps", vals)
            if "engine" in vals and vals["engine"] != old:
                self.restart = True
            self.cmds.append(vals)
            self.hub.send_json(self.snapshot())

    def snapshot(self):
        g = self.cfg.get("gps")
        g.setdefault("engine", "fix")
        return {"t": "gps_status", "error": self.error, "has_receiver": bool(shutil.which("gnss-sdr")), **g}

    def run(self):
        while not self.stop_evt.is_set():
            self.restart = False
            engine = self.cfg.get("gps").get("engine", "fix")
            if engine == "fix" and shutil.which("gnss-sdr"):
                GnssReceiver(self).run()
            else:
                if engine == "fix":
                    self.hub.send_json({"t": "toast", "msg": "gnss-sdr not installed - running quick sky check"})
                self._run_acq()

    def _run_acq(self):
        code_f = _code_ffts()
        while not self.stop_evt.is_set() and not self.restart:
            sdr = None
            try:
                sdr = RtlSdr(0)
                g = self.cfg.get("gps")
                sdr.set_sample_rate(FS)
                sdr.set_ppm(int(self.cfg.get("radio").get("ppm", 0)))
                sdr.set_gain(g.get("gain"))
                sdr.set_bias_tee(bool(g.get("biast")))
                sdr.set_center_freq(L1)
                sdr.reset_buffer()
                self.error = None
                self.hub.send_json(self.snapshot())
                for _ in range(4):
                    sdr.read(65536)
                while not self.stop_evt.is_set() and not self.restart:
                    while self.cmds:
                        c = self.cmds.pop(0)
                        if "gain" in c:
                            sdr.set_gain(c["gain"])
                        if "biast" in c:
                            sdr.set_bias_tee(bool(c["biast"]))
                        sdr.read(65536)
                    sdr.flush()  # drop samples buffered while we were computing
                    sig = sdr.read(N_MS * MS)
                    t0 = time.time()
                    res = acquire(sig, code_f)
                    now = time.time()
                    for r in res:
                        if r["detected"]:
                            self.last_seen[r["prn"]] = now
                        ls = self.last_seen.get(r["prn"])
                        r["ago"] = round(now - ls) if ls else None
                    self.hub.send_json({"t": "gps", "engine": "acq", "sats": res, "elapsed": round(now - t0, 2),
                                        "count": sum(r["detected"] for r in res), "time": now})
            except (RtlSdrError, OSError) as e:
                self.error = str(e)
                self.hub.send_json(self.snapshot())
                self.stop_evt.wait(3)
            finally:
                if sdr:
                    try:
                        sdr.set_bias_tee(False)
                    except Exception:
                        pass
                    sdr.close()
