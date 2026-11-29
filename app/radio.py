"""Radio worker: owns the dongle, produces waterfall + audio, runs the scanner and recorder."""
import json
import os
import queue
import struct
import threading
import time
import wave
from datetime import datetime

import numpy as np

from collections import deque
from config import REC_DIR
from dsp import MODES, Demodulator, Spectrum
from rtlsdr import RtlSdr, RtlSdrError

CHUNK = 65536
RATES = (1_024_000, 2_048_000, 2_560_000)
FFT_SIZES = (1024, 2048, 4096, 8192)

MSG_FFT = 1
MSG_AUDIO = 2


class Recorder:
    def __init__(self):
        self.wav = None
        self.name = None
        self.started = 0.0

    @property
    def active(self):
        return self.wav is not None

    def start(self, freq, mode, rate):
        self.stop()
        REC_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.name = f"{stamp}_{freq / 1e6:.4f}MHz_{mode}.wav"
        self.wav = wave.open(str(REC_DIR / self.name), "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(int(round(rate)))
        self.started = time.time()
        return self.name

    def write(self, pcm):
        if self.wav:
            self.wav.writeframes(pcm.tobytes())

    def stop(self):
        if self.wav:
            try:
                self.wav.close()
            finally:
                self.wav = None


IQ_DIR = REC_DIR.parent / "iq"
IQ_MAX_BYTES = int(float(os.environ.get("IQ_MAX_GB", "4")) * 1e9)
IQ_SCALE = 16384


class IqRecorder:
    """Writes the ~256 kHz channel around the tuned frequency as interleaved int16 (cs16) + a .json sidecar,
    so transmissions can be identified and decoded later (e.g. once a key is known)."""

    def __init__(self):
        self.f = None
        self.meta = None
        self.path = None
        self.samples = 0

    @property
    def active(self):
        return self.f is not None

    def start(self, freq, rate, mode, bw, source="manual", name=""):
        self.stop()
        IQ_DIR.mkdir(parents=True, exist_ok=True)
        self._prune()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"{stamp}_{freq / 1e6:.4f}MHz"
        self.path = IQ_DIR / f"{base}.cs16"
        self.meta = {"freq": int(freq), "rate": int(round(rate)), "mode": mode, "bw": int(bw), "source": source,
                     "name": name, "start": time.time(), "scale": IQ_SCALE, "format": "cs16"}
        self.f = open(self.path, "wb")
        self.samples = 0
        return self.path.name

    def write(self, x):
        if self.f is None or x is None or not len(x):
            return
        out = np.empty(2 * len(x), np.int16)
        out[0::2] = np.clip(x.real * IQ_SCALE, -32767, 32767)
        out[1::2] = np.clip(x.imag * IQ_SCALE, -32767, 32767)
        self.f.write(out.tobytes())
        self.samples += len(x)

    def stop(self):
        if self.f is None:
            return None
        self.f.close()
        self.f = None
        self.meta.update(end=time.time(), duration=round(self.samples / self.meta["rate"], 2))
        side = self.path.with_suffix(".json")
        side.write_text(json.dumps(self.meta, indent=1))
        if self.samples < self.meta["rate"] * 0.1:  # too short to be useful
            self.path.unlink(missing_ok=True)
            side.unlink(missing_ok=True)
            return None
        return self.path.name

    @staticmethod
    def _prune():
        """keep the I/Q folder under IQ_MAX_GB by deleting the oldest captures."""
        files = sorted(IQ_DIR.glob("*.cs16"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and total > IQ_MAX_BYTES:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)


class Scanner:
    """Uses the FFT to evaluate every channel inside the current tuning window at once,
    so in-band scanning needs no retuning at all."""

    def __init__(self, radio):
        self.r = radio
        self.active = False
        self.state = "idle"
        self.channels = []
        self.windows = []
        self.wi = 0
        self.settle = 0
        self.dwell = []
        self.hold = None
        self.last_active = 0.0
        self.lockout = {}  # freq -> expiry time (inf = skipped until stop)
        self.hang = 2.0
        self.autorecord = False
        self.snr = None        # if set: trigger at noise floor + snr dB instead of the radio squelch
        self.hold_thr = None
        self.label = ""
        # auto scan options
        self.interval_ms = 64
        self.max_hold = 0.0    # 0 = hold as long as the channel stays active
        self.rec_audio = False
        self.rec_iq = False
        self.identify = False
        self.hit = None
        self.hits = deque(maxlen=300)
        try:  # keep the hit log across restarts / mode switches
            lines = (REC_DIR.parent / "autoscan_log.jsonl").read_text().splitlines()[-600:]
            seen = set()
            for ln in reversed(lines):  # newest first; a hit may appear twice (before/after identification)
                h = json.loads(ln)
                if h.get("id") not in seen:
                    seen.add(h.get("id"))
                    self.hits.append(h)
        except (OSError, ValueError):
            pass
        self.cycles = 0
        self.t_cycle = 0.0
        self.last_cycle_s = None

    def info(self):
        h = self.hold
        hit = self.hit
        return {
            "t": "scan",
            "active": self.active,
            "state": self.state,
            "label": self.label,
            "hang": self.hang,
            "interval_ms": self.interval_ms,
            "max_hold": self.max_hold,
            "rec_audio": self.rec_audio, "rec_iq": self.rec_iq, "identify": self.identify,
            "channels": len(self.channels),
            "window": self.wi + 1 if self.windows else 0,
            "windows": len(self.windows),
            "window_range": self._wrange(),
            "cycles": self.cycles,
            "cycle_s": self.last_cycle_s,
            "hold": {"freq": h["freq"], "name": h.get("name", ""), "mode": h["mode"],
                     "since": hit["start"] if hit else None, "peak": hit["peak"] if hit else None} if h else None,
            "lockout": len(self.lockout),
            "hits": len(self.hits),
        }

    def _wrange(self):
        if not self.windows or self.wi < 0:
            return None
        w = self.windows[self.wi][1]
        return [w[0]["freq"], w[-1]["freq"]]

    def hits_msg(self):
        return {"t": "autoscan_hits", "list": list(self.hits)}

    def muted(self):
        """While searching, audio would just be noise from hopping around."""
        return self.active and self.state != "hold"

    def start(self, channels, hang=2.0, autorecord=False, snr=None, label="", interval_ms=None, max_hold=0,
              rec_audio=None, rec_iq=False, identify=False):
        self.snr = float(snr) if snr else None
        self.label = label
        self.interval_ms = max(32, min(int(interval_ms or 64), 60_000))
        self.max_hold = max(0.0, float(max_hold or 0))
        self.rec_audio = bool(autorecord if rec_audio is None else rec_audio)
        self.rec_iq = bool(rec_iq)
        self.identify = bool(identify) and self.rec_iq
        self.autorecord = self.rec_audio or self.rec_iq
        self.cycles = 0
        self.t_cycle = time.time()
        self.last_cycle_s = None
        fs = self.r.p["rate"]
        lo = 500e3 if self.r.hf_capable() else 24e6
        chans = sorted((c for c in channels if lo <= c["freq"] <= 1.766e9), key=lambda c: c["freq"])
        if not chans:
            raise ValueError("No channels to scan")
        span = 0.8 * fs
        windows, cur = [], []
        for c in chans:
            if cur and c["freq"] + c["bw"] / 2 - (cur[0]["freq"] - cur[0]["bw"] / 2) > span:
                windows.append(cur)
                cur = []
            cur.append(c)
        windows.append(cur)
        self.windows = []
        for w in windows:
            mid = (w[0]["freq"] + w[-1]["freq"]) / 2
            # keep the DC spike at least 3 kHz away from any channel centre
            centre = mid
            for d in sorted(range(-60000, 60001, 500), key=abs):
                if min(abs(c["freq"] - (mid + d)) for c in w) >= 3000:
                    centre = mid + d
                    break
            self.windows.append((centre, w))
        self.channels = chans
        self.hang = float(hang)
        self.lockout = {}  # freq -> expiry time (inf = skipped until stop)
        self.active = True
        self.hold = None
        self.wi = -1
        self._next()

    def stop(self):
        if self.active and self.hold:
            self._finish_hit()
        self.active = False
        self.state = "idle"
        self.hold = None
        self.r.emit_scan()

    def skip(self):
        if self.hold:
            self.lockout[self.hold["freq"]] = float("inf")
            self._release()

    def _locked(self, f):
        exp = self.lockout.get(f)
        if exp is None:
            return False
        if exp < time.time():
            del self.lockout[f]
            return False
        return True

    def _next(self):
        self.wi = (self.wi + 1) % len(self.windows)
        if self.wi == 0:
            now = time.time()
            if self.cycles or now - self.t_cycle > 0.01:
                self.last_cycle_s = round(now - self.t_cycle, 2)
            self.cycles += 1
            self.t_cycle = now
        centre, _ = self.windows[self.wi]
        changed = self.r.retune(centre)
        self.settle = 2 if changed else 0
        self.dwell = []
        self.state = "search"
        self.r.emit_scan()

    def _start_hit(self, c, level):
        now = time.time()
        self.hit = {"id": f"{int(now * 1000)}", "start": now, "freq": c["freq"], "name": c.get("name", ""),
                    "mode": c["mode"], "peak": round(float(level), 1), "audio": None, "iq": None, "type": None}
        if self.autorecord:
            self.r.record(True, audio=self.rec_audio, iq=self.rec_iq, source="autoscan", name=c.get("name", ""))

    def _finish_hit(self):
        hit, self.hit = self.hit, None
        if not hit:
            return
        audio, iq = self.r.record(False) if self.autorecord else (None, None)
        hit.update(end=time.time(), duration=round(time.time() - hit["start"], 1), audio=audio, iq=iq)
        self.hits.appendleft(hit)
        self.r.hub.send_json({"t": "autoscan_hit", "hit": hit})
        try:
            with open(REC_DIR.parent / "autoscan_log.jsonl", "a") as f:
                f.write(json.dumps(hit) + "\n")
        except OSError:
            pass
        if self.identify and iq:
            threading.Thread(target=self._identify, args=(hit,), daemon=True).start()

    def _identify(self, hit):
        import analysis
        import offline
        try:
            iq, meta = analysis.load_iq(IQ_DIR / hit["iq"], max_seconds=30)
            rep = offline.identify_iq(iq, meta.get("rate", 256000), meta)
            hit.update(type=rep["type"], label=rep["label"], confidence=rep["confidence"], suggest=rep["suggest"])
            side = (IQ_DIR / hit["iq"]).with_suffix(".json")
            meta = json.loads(side.read_text())
            meta["analysis"] = rep
            side.write_text(json.dumps(meta, indent=1))
        except Exception as e:  # analysis must never take the radio down
            hit.update(type="error", label=f"analysis failed: {e}")
        try:
            with open(REC_DIR.parent / "autoscan_log.jsonl", "a") as f:
                f.write(json.dumps(hit) + "\n")
        except OSError:
            pass
        self.r.hub.send_json({"t": "autoscan_hit", "hit": hit})

    def _release(self):
        self._finish_hit()
        self.hold = None
        if len(self.windows) > 1:
            self._next()
        else:
            self.state = "search"
            self.settle = 1
            self.dwell = []
            self.r.emit_scan()

    def on_chunk(self, pwr, level, sq_open):
        if not self.active:
            return
        now = time.time()
        if self.state == "hold":
            active = (level > self.hold_thr) if self.hold_thr is not None else sq_open
            if active:
                self.last_active = now
                if self.hit:
                    self.hit["peak"] = round(max(self.hit["peak"], float(level)), 1)
            if not active and now - self.last_active > self.hang:
                self._release()
            elif self.max_hold and self.hit and now - self.hit["start"] > self.max_hold:
                # continuous signal (e.g. broadcast): move on and ignore it for a minute
                self.lockout[self.hold["freq"]] = now + 60
                self._release()
            return
        if self.settle > 0:
            self.settle -= 1
            return
        centre, chans = self.windows[self.wi]
        fs = self.r.p["rate"]
        n = len(pwr)
        binhz = fs / n
        enbw = self.r.spectrum.enbw
        noise_bin = float(np.median(pwr)) + 1e-15
        levels, thrs = [], []
        for c in chans:
            mbw = min(c["bw"], 100000) if c["mode"] == "WFM" else c["bw"]
            lo = int((c["freq"] - mbw / 2 - centre) / binhz + n / 2)
            hi = int((c["freq"] + mbw / 2 - centre) / binhz + n / 2) + 1
            lo, hi = max(lo, 0), min(hi, n)
            levels.append(10 * np.log10(np.sum(pwr[lo:hi]) / enbw + 1e-15) if hi > lo else -200)
            if self.snr is not None:  # noise in this channel's bandwidth + required SNR
                thrs.append(10 * np.log10(noise_bin * max(hi - lo, 1) / enbw) + self.snr)
            else:
                thrs.append(self.r.p["squelch"])
        self.dwell.append(levels)
        # the switching interval: how long each tuning step is watched (in FFT chunks, at least 2)
        chunk_ms = 1000 * CHUNK / fs
        if len(self.dwell) < max(2, int(round(self.interval_ms / chunk_ms))):
            # still dwelling, but react immediately to a strong signal
            lv = np.array(levels)
            if not np.any((lv > np.array(thrs)) & np.array([not self._locked(c["freq"]) for c in chans])):
                return
        best = np.max(np.array(self.dwell), axis=0)
        self.dwell = []
        cands = [(lv - th, c, th, lv) for lv, c, th in zip(best, chans, thrs) if lv > th and not self._locked(c["freq"])]
        if cands:
            _, c, th, lv = max(cands, key=lambda t: t[0])
            # the demodulator's channel level reads a little differently from the FFT estimate: keep 3 dB slack
            self.hold_thr = (th - 3.0) if self.snr is not None else None
            self.hold = c
            self.state = "hold"
            self.last_active = now
            self.r.listen(c, centre)
            self._start_hit(c, lv)
            self.r.emit_scan()
        elif len(self.windows) > 1:
            self._next()
        elif now - getattr(self, "_last_emit", 0) > 1.0:  # single tuning step: just keep the page's clock moving
            self._last_emit = now
            self.cycles += 1
            self.r.emit_scan()


class Survey:
    """Channel finder: sweeps a preset (fixed channel grid) or an open range (peak detection)
    and accumulates every active signal into a persistent list for channel surfing."""

    SETTLE = 2  # chunks discarded after a retune
    DWELL = 3   # chunks averaged per window
    MIN_WIDTH = 4000  # open sweep: ignore carriers/spurs narrower than this (Hz)
    SPUR_CLOCKS = (28_800_000, 48_000_000)

    def __init__(self, radio):
        self.r = radio
        self.active = False
        self.preset = None
        self.label = ""
        self.kind = "grid"
        self.windows = []
        self.wi = 0
        self.passes = 0
        self.repeat = False
        self.thr = 10.0
        self.acc = None
        self.n_acc = 0
        self.settle = 0
        self.t0 = 0.0
        self.restore = None
        self.found = {int(c["freq"]): c for c in radio.cfg.get("channels")}
        self._dirty = False
        self._last_emit = 0.0
        self.run = {}          # entries found during the current/last run (for "save as list")
        self.run_new = 0
        self.rejected = {"narrow": 0, "spur": 0}
        self.span = (0, 0)
        self.t_end = None
        self._win_t = 0.0

    # ---------------------------------------------------------------- state
    def info(self):
        n = len(self.windows) or 1
        done = (self.passes * n + self.wi) if self.active else 0
        now = time.time()
        rate = (now - self.t0) / done if done else None
        eta = None if (not rate or self.repeat) else round(rate * (n - self.wi))
        return {"t": "survey", "active": self.active, "preset": self.preset, "label": self.label,
                "kind": self.kind, "window": self.wi + 1 if self.active else 0, "windows": len(self.windows),
                "progress": round(self.wi / n, 3) if self.active else 0, "passes": self.passes,
                "eta": eta, "repeat": self.repeat, "thr": self.thr,
                "lo": self.span[0], "hi": self.span[1], "started": self.t0,
                "elapsed": round((self.t_end or now) - self.t0, 1) if self.t0 else 0,
                "run_count": len(self.run), "run_new": self.run_new, "rejected": dict(self.rejected),
                "win_per_s": round(1 / rate, 2) if rate else None}

    def run_list(self):
        return sorted((dict(e) for e in self.run.values()), key=lambda c: c["freq"])

    def channels(self):
        return sorted(self.found.values(), key=lambda c: c["freq"])

    def emit_channels(self, force=False):
        now = time.time()
        if force or (self._dirty and now - self._last_emit > 1.0):
            self._dirty = False
            self._last_emit = now
            self.r.hub.send_json({"t": "channels", "list": self.channels()})

    def save(self):
        self.r.cfg.update("channels", self.channels())

    # ---------------------------------------------------------------- control
    def start(self, preset, thr=10.0, repeat=False, custom=None):
        from bands import PRESETS, VHF_MIN, MAX
        fs = self.r.p["rate"]
        span = 0.8 * fs
        if preset == "custom":
            c = custom or {}
            start, stop = int(c["start"]), int(c["stop"])
            step = int(c.get("step") or 0)
            if stop <= start:
                raise ValueError("Stop must be above start")
            if step:
                from bands import grid
                spec = {"label": "Custom", "kind": "grid",
                        "channels": lambda: grid(start, stop, step, c.get("mode", "NFM"), int(c.get("bw") or 12500))}
            else:
                spec = {"label": "Custom sweep", "kind": "open", "start": start, "stop": stop}
        elif preset in PRESETS:
            spec = PRESETS[preset]
        else:
            raise ValueError("Unknown preset")
        hf = self.r.hf_capable()
        self.kind = spec["kind"]
        self.windows = []
        if self.kind == "grid":
            chans = spec["channels"]()
            if not hf:
                chans = [c for c in chans if c["freq"] >= VHF_MIN]
                if not chans:
                    raise ValueError("This band is HF - needs an RTL-SDR Blog V4 or HF direct sampling (settings)")
            for c in chans:
                c["band"] = spec["label"]
            chans.sort(key=lambda c: c["freq"])
            cur = []
            for c in chans:
                if cur and c["freq"] + c["bw"] / 2 - (cur[0]["freq"] - cur[0]["bw"] / 2) > span:
                    self.windows.append(self._centre(cur))
                    cur = []
                cur.append(c)
            self.windows.append(self._centre(cur))
        else:
            lo = spec.get("hf_start", spec["start"]) if hf else spec["start"]
            hi = min(spec["stop"], MAX)
            lo = max(lo, 500_000)
            f = lo + span / 2
            while f - span / 2 < hi:
                self.windows.append((int(f), None, (int(f - span / 2), int(min(f + span / 2, hi)))))
                f += span
        if self.r.scanner.active:
            self.r.scanner.stop()
        self.preset, self.label = preset, spec["label"]
        self.thr, self.repeat = float(thr), bool(repeat)
        self.restore = (self.r.p["center"], self.r.p["freq"])
        self.passes, self.wi = 0, -1
        self.run, self.run_new = {}, 0
        self.rejected = {"narrow": 0, "spur": 0}
        self.span = (self._wspan(self.windows[0])[0], self._wspan(self.windows[-1])[1])
        self.active = True
        self.t0 = self._win_t = time.time()
        self.t_end = None
        self.r.hub.send_json({"t": "survey_begin", "label": self.label, "kind": self.kind,
                              "lo": self.span[0], "hi": self.span[1], "windows": len(self.windows),
                              "thr": self.thr, "rate": fs, "fft": len(self.r.spectrum.win),
                              "windows_list": [self._wspan(w) for w in self.windows]})
        self._next()

    @staticmethod
    def _wspan(w):
        centre, chans, rng = w
        if chans is not None:
            return (int(chans[0]["freq"] - chans[0]["bw"] / 2), int(chans[-1]["freq"] + chans[-1]["bw"] / 2))
        return rng

    @staticmethod
    def _centre(chans):
        mid = (chans[0]["freq"] + chans[-1]["freq"]) / 2
        for d in sorted(range(-60000, 60001, 500), key=abs):
            if min(abs(c["freq"] - (mid + d)) for c in chans) >= 3000:
                return (int(mid + d), chans, None)
        return (int(mid), chans, None)

    def stop(self, restore=True):
        if not self.active:
            return
        self.active = False
        self.t_end = time.time()
        self.save()
        if restore and self.restore:
            self.r.retune(self.restore[0])
            self.r.p["freq"] = self.restore[1]
            self.r.emit()
        self.r.hub.send_json(self.info())
        self.emit_channels(force=True)

    def clear(self, band=None):
        if band:
            self.found = {k: v for k, v in self.found.items() if v.get("band") != band}
        else:
            self.found = {}
        self.save()
        self.emit_channels(force=True)

    def delete(self, freq):
        self.found.pop(int(freq), None)
        self.save()
        self.emit_channels(force=True)

    def _next(self):
        self.wi += 1
        if self.wi >= len(self.windows):
            self.passes += 1
            self.save()
            if not self.repeat:
                self.stop()
                self.r.hub.send_json({"t": "toast", "msg": f"{self.label}: survey done, {len(self.found)} channels in list"})
                return
            self.wi = 0
        centre = self.windows[self.wi][0]
        changed = self.r.retune(centre)
        self.settle = self.SETTLE if changed else 0
        self.acc, self.n_acc = None, 0
        if time.time() - self._last_emit > 0.5 or self.wi == 0:
            self.r.hub.send_json(self.info())

    # ---------------------------------------------------------------- per chunk
    def on_chunk(self, pwr):
        if not self.active:
            return
        if self.settle > 0:
            self.settle -= 1
            return
        self.acc = pwr.copy() if self.acc is None else self.acc + pwr
        self.n_acc += 1
        if self.n_acc < self.DWELL:
            return
        p = self.acc / self.n_acc
        centre, chans, rng = self.windows[self.wi]
        before = dict(self.rejected)
        if chans is not None:
            hits, noise = self._grid(p, centre, chans)
        else:
            hits, noise = self._open(p, centre, rng)
        now = time.time()
        lo, hi = self._wspan(self.windows[self.wi])
        self.r.hub.send_json({
            "t": "survey_win", "i": self.wi, "n": len(self.windows), "pass": self.passes,
            "lo": lo, "hi": hi, "centre": centre, "noise": round(noise, 1), "ms": round((now - self._win_t) * 1000),
            "chans": len(chans) if chans is not None else None,
            "rej": {k: self.rejected[k] - before[k] for k in self.rejected},
            "hits": hits, "run_count": len(self.run), "run_new": self.run_new,
        })
        self._win_t = now
        self.emit_channels()
        self._next()

    def _bins(self, p, centre):
        fs = self.r.p["rate"]
        n = len(p)
        binhz = fs / n
        freqs = centre + (np.arange(n) - n / 2) * binhz
        usable = np.abs(freqs - centre) <= 0.42 * fs
        usable[n // 2 - 3: n // 2 + 4] = False  # DC spike
        noise = float(np.median(p[usable])) + 1e-15
        return freqs, binhz, usable, noise

    @staticmethod
    def _hit(e, snr, new):
        return {"freq": e["freq"], "mode": e["mode"], "snr": round(float(snr), 1), "new": new,
                "name": e.get("name", ""), "width": e.get("width")}

    def _record(self, c, snr, level):
        now = time.time()
        key = int(c["freq"])
        e = self.found.get(key)
        if e is None:
            # the same signal may already be listed from a neighbouring slot/window: keep the stronger one
            near = [k for k, v in self.found.items()
                    if v["mode"] == c["mode"] and abs(k - key) < 0.95 * max(v["bw"], c["bw"])]
            if near:
                k0 = max(near, key=lambda k: self.found[k].get("peak", -99))
                if snr <= self.found[k0].get("peak", -99) + 1.0:
                    e = self.found[k0]
                else:
                    e = self.found.pop(k0)
                    e.update(freq=key, name=c.get("name", ""), bw=c["bw"], peak=-99.0)
                    self.found[key] = e
        new = e is None
        if e is None:
            e = dict(c, hits=0, first=now)
            self.found[key] = e
        e["hits"] = e.get("hits", 0) + 1
        e["last"] = now
        e["snr"] = round(float(snr), 1)
        e["peak"] = round(max(e.get("peak", -99.0), float(snr)), 1)
        e["level"] = round(float(level), 1)
        if int(e["freq"]) not in self.run:
            self.run[int(e["freq"])] = e
            self.run_new += 1 if new else 0
        self._dirty = True
        return e, new

    def _grid(self, p, centre, chans):
        freqs, binhz, usable, noise = self._bins(p, centre)
        n = len(p)
        enbw = self.r.spectrum.enbw
        hits = []
        for c in chans:
            # WFM: measure only the centre 100 kHz so neighbours' deviation and HD Radio sidebands don't count
            mbw = min(c["bw"], 100000) if c["mode"] == "WFM" else c["bw"]
            lo = int((c["freq"] - mbw / 2 - centre) / binhz + n / 2)
            hi = int((c["freq"] + mbw / 2 - centre) / binhz + n / 2) + 1
            lo, hi = max(lo, 0), min(hi, n)
            if hi <= lo:
                continue
            lvl = float(np.sum(p[lo:hi])) / enbw
            snr = 10 * np.log10(lvl / (noise * (hi - lo) / enbw))
            if snr >= self.thr:
                hits.append((snr, 10 * np.log10(lvl + 1e-15), c))
        # keep only the local maximum where channels overlap (e.g. FM 100 kHz grid vs 180 kHz signal)
        hits.sort(key=lambda h: -h[0])
        kept = []
        for snr, lvl, c in hits:
            if all(abs(c["freq"] - k["freq"]) >= 0.95 * max(c["bw"], k["bw"]) for _, _, k in kept):
                kept.append((snr, lvl, c))
        out = []
        for snr, lvl, c in kept:
            e, new = self._record(c, snr, lvl)
            out.append(self._hit(e, snr, new))
        return out, 10 * np.log10(noise)

    def _open(self, p, centre, rng):
        from bands import guess_mode, snap, us_tv_channel, ATSC_PILOT
        freqs, binhz, usable, noise = self._bins(p, centre)
        usable &= (freqs >= rng[0]) & (freqs <= rng[1])
        db = 10 * np.log10(p / noise)
        mask = (db >= self.thr) & usable
        idx = np.flatnonzero(mask)
        out = []
        noise_db = 10 * np.log10(noise)
        if not len(idx):
            return out, noise_db
        # group bins into signals, bridging gaps of up to 3 bins
        splits = np.flatnonzero(np.diff(idx) > 4) + 1
        enbw = self.r.spectrum.enbw
        for run in np.split(idx, splits):
            lo, hi = run[0], run[-1] + 1
            seg = p[lo:hi]
            # occupied width 15 dB down from the peak: a bare carrier or clock spur stays ~2-3 bins wide
            peak_db = float(db[lo:hi].max())
            width = float(np.sum(db[lo:hi] >= max(self.thr, peak_db - 15))) * binhz
            fcent = float(np.sum(seg * freqs[lo:hi]) / np.sum(seg))
            tv = us_tv_channel(fcent)
            if tv and (abs(fcent - (tv[1] + ATSC_PILOT)) < 6000 or width >= 200000):
                # ATSC digital TV: narrow pilot 309 kHz above the channel edge plus a ~5.4 MHz data plateau.
                # Can't be demodulated (6 MHz > RTL-SDR bandwidth) but it's worth naming.
                e, new = self._record({"freq": int(tv[1] + ATSC_PILOT), "mode": "DTV", "bw": 6_000_000,
                                       "name": f"ATSC TV · RF {tv[0]}", "band": "TV (ATSC)",
                                       "width": 6_000_000}, peak_db, 10 * np.log10(float(np.sum(seg)) / enbw + 1e-15))
                out.append(self._hit(e, peak_db, new))
                continue
            if width < self.MIN_WIDTH:
                self.rejected["narrow"] += 1
                continue
            fc = float(freqs[lo + int(np.argmax(seg))])
            if width <= 6000 and any(abs(fc - round(fc / h) * h) < 3000 for h in self.SPUR_CLOCKS):
                self.rejected["spur"] += 1
                continue  # harmonic of the dongle's 28.8 MHz crystal or the 48 MHz USB clock
            f = float(np.sum(seg * freqs[lo:hi]) / np.sum(seg))
            mode, bw, step = guess_mode(f, width)
            if mode == "WFM" and width < 30000:
                mode, bw = "NFM", 12500
            f = snap(f, step)
            snr = float(db[lo:hi].max())
            lvl = 10 * np.log10(float(np.sum(seg)) / enbw + 1e-15)
            e, new = self._record({"freq": f, "mode": mode, "bw": bw, "name": "", "band": self.label,
                                   "width": int(width)}, snr, lvl)
            out.append(self._hit(e, snr, new))
        return out, noise_db


class RadioWorker(threading.Thread):
    def __init__(self, hub, cfg):
        super().__init__(daemon=True, name="radio")
        self.hub = hub
        self.cfg = cfg
        self.p = cfg.get("radio")
        if self.p["rate"] not in RATES:
            self.p["rate"] = 2_048_000
        self.cmds = queue.Queue()
        self.stop_evt = threading.Event()
        self.sdr = None
        self.device = None
        self.error = None
        self.rec = Recorder()
        self.iqrec = IqRecorder()
        self.scanner = Scanner(self)
        self.survey = Survey(self)
        self.spectrum = Spectrum(self.p["fft"])
        self.demod = None
        self.skip = 0
        self.sq_open = False
        self.level = -200.0

    # ---------------------------------------------------------------- public api (any thread)
    def command(self, msg):
        self.cmds.put(msg)

    def stop(self):
        self.stop_evt.set()

    def snapshot(self):
        p = dict(self.p)
        p.update(
            t="radio",
            device=self.device,
            error=self.error,
            recording=(self.rec.name if self.rec.active else None) or
                      (self.iqrec.path.name if self.iqrec.active else None),
            recording_iq=self.iqrec.active,
            modes=MODES,
            rates=RATES,
            fft_sizes=FFT_SIZES,
            audio_rate=self.demod.audio_rate if self.demod else 32000,
        )
        return p

    def hello_extra(self):
        from bands import preset_list
        return [self.scanner.info(), self.survey.info(), self.scanner.hits_msg(),
                {"t": "autoscan_cfg", **self.cfg.get("autoscan")},
                {"t": "channels", "list": self.survey.channels()},
                {"t": "presets", "list": preset_list(), "hf": self.hf_capable()}]

    def hf_capable(self):
        d = self.device or {}
        return bool(d.get("hf")) or self.p.get("direct", 0) != 0

    # ---------------------------------------------------------------- helpers (worker thread)
    def emit(self):
        self.hub.send_json(self.snapshot())

    def emit_scan(self):
        self.hub.send_json(self.scanner.info())

    def save(self):
        self.cfg.update("radio", {k: v for k, v in self.p.items()})

    def retune(self, centre):
        centre = int(round(centre))
        if centre == self.p["center"]:
            return False
        self.p["center"] = centre
        if self.sdr:
            self.sdr.set_center_freq(centre)
            self.skip = 2
        return True

    def listen(self, ch, centre=None):
        self.p["freq"] = int(ch["freq"])
        if ch.get("mode") and (ch["mode"] != self.p["mode"] or ch.get("bw") != self.p["bw"]):
            self.p["mode"] = ch["mode"]
            self.p["bw"] = int(ch.get("bw") or MODES[ch["mode"]])
            self.demod.set_mode(self.p["mode"], self.p["bw"])
        self.emit()

    def record(self, on, audio=True, iq=None, source="manual", name=""):
        """Start/stop recording. Returns (audio_file, iq_file) when stopping."""
        if iq is None:
            iq = bool(self.p.get("rec_iq"))
        files = (None, None)
        if on:
            if audio and not self.rec.active:
                self.rec.start(self.p["freq"], self.p["mode"], self.demod.audio_rate if self.demod else 32000)
            if iq and not self.iqrec.active and self.demod:
                self.iqrec.start(self.p["freq"], self.demod.if_rate, self.p["mode"], self.p["bw"], source, name)
        else:
            a = self.rec.name if self.rec.active else None
            if self.rec.active:
                self.rec.stop()
            i = self.iqrec.stop() if self.iqrec.active else None
            files = (a, i)
            if a or i:
                self.hub.send_json({"t": "recordings_changed"})
        self.emit()
        return files

    def _ensure_in_band(self):
        fs = self.p["rate"]
        margin = 0.45 * fs - self.p["bw"] / 2
        if abs(self.p["freq"] - self.p["center"]) > margin:
            self.retune(self.p["freq"])

    def _apply(self, msg):
        t = msg.get("t")
        if t == "set":
            restart_dsp = False
            for k, v in msg.items():
                if k == "t" or k not in self.p:
                    continue
                if k == "freq":
                    if self.scanner.active and not msg.get("from_scanner"):
                        self.scanner.stop()
                    if self.survey.active:
                        self.survey.stop(restore=False)
                    self.p["freq"] = int(v)
                    self._ensure_in_band()
                elif k == "center":
                    self.retune(v)
                elif k == "mode" and v in MODES:
                    self.p["mode"] = v
                    if "bw" not in msg:
                        self.p["bw"] = MODES[v]
                    restart_dsp = True
                elif k == "bw":
                    self.p["bw"] = int(v)
                    restart_dsp = True
                elif k == "gain":
                    self.p["gain"] = None if v in (None, "auto") else float(v)
                    if self.sdr:
                        self.sdr.set_gain(self.p["gain"])
                elif k == "ppm":
                    self.p["ppm"] = int(v)
                    if self.sdr:
                        self.sdr.set_ppm(self.p["ppm"])
                elif k == "squelch":
                    self.p["squelch"] = float(v)
                elif k == "fft" and int(v) in FFT_SIZES:
                    self.p["fft"] = int(v)
                    self.spectrum.set_size(self.p["fft"])
                elif k == "rate" and int(v) in RATES:
                    self.p["rate"] = int(v)
                    if self.sdr:
                        self.sdr.set_sample_rate(self.p["rate"])
                    self.demod = Demodulator(self.p["rate"], self.p["mode"], self.p["bw"])
                    self.skip = 2
                    self._ensure_in_band()
                elif k == "rec_iq":
                    self.p["rec_iq"] = bool(v)
                elif k == "biast":
                    self.p["biast"] = bool(v)
                    if self.sdr:
                        self.sdr.set_bias_tee(self.p["biast"])
                elif k == "direct":
                    self.p["direct"] = int(v)
                    if self.sdr:
                        self.sdr.set_direct_sampling(self.p["direct"])
            if restart_dsp and self.demod:
                self.demod.set_mode(self.p["mode"], self.p["bw"])
                self.p["bw"] = self.demod.bw
            self.save()
            self.emit()
        elif t == "record":
            self.record(bool(msg.get("on")))
        elif t == "scan":
            a = msg.get("action")
            if a == "start":
                sc = {k: msg[k] for k in ("start", "stop", "step", "mode", "bw", "hang", "autorecord") if k in msg}
                self.cfg.update("scanner", sc)
                sc = self.cfg.get("scanner")
                if msg.get("source") in ("bookmarks", "channels", "list"):
                    if msg["source"] == "bookmarks":
                        src = self.cfg.get("bookmarks")
                    elif msg["source"] == "list":
                        lst = next((x for x in self.cfg.get("lists") if x["name"] == msg.get("name")), None)
                        if not lst:
                            raise ValueError("No such list")
                        src = lst["items"]
                    else:
                        src = self.survey.channels()
                    band = msg.get("band")
                    only = set(int(f) for f in msg["freqs"]) if msg.get("freqs") else None
                    chans = [
                        {"freq": int(b["freq"]), "mode": b.get("mode", "NFM"),
                         "bw": int(b.get("bw") or MODES.get(b.get("mode", "NFM"), 12500)), "name": b.get("name", "")}
                        for b in src if (not band or b.get("band") == band) and (only is None or int(b["freq"]) in only)
                        and b.get("mode") in MODES  # skip e.g. digital TV entries
                    ]
                    label = {"bookmarks": "bookmarks", "list": f"“{msg.get('name')}”"}.get(msg["source"], "scan results")
                    if self.survey.active:
                        self.survey.stop(restore=False)
                elif msg.get("source") == "all":
                    # whole spectrum, with each band's usual channel spacing and mode
                    from bands import HF_MIN, MAX, VHF_MIN
                    lo = HF_MIN if self.hf_capable() else VHF_MIN
                    plan = [(lo, 30e6, 10_000, "AM", 8000), (30e6, 87.5e6, 12_500, "NFM", 12500),
                            (87.5e6, 108e6, 100_000, "WFM", 180000), (108e6, 137e6, 25_000, "AM", 8000),
                            (137e6, MAX, 12_500, "NFM", 12500)]
                    chans = []
                    for a, b, step, mode, bw in plan:
                        f = max(a, lo)
                        f = step * np.ceil(f / step)
                        while f < b:
                            chans.append({"freq": int(f), "mode": mode, "bw": bw, "name": ""})
                            f += step
                    label = "all frequencies"
                    if self.survey.active:
                        self.survey.stop(restore=False)
                elif msg.get("source") == "preset":
                    from bands import PRESETS
                    spec = PRESETS.get(msg.get("preset"))
                    if not spec or spec["kind"] != "grid":
                        raise ValueError("Pick a band with fixed channels (e.g. GMRS, FRS, MURS)")
                    chans = [{"freq": c["freq"], "mode": c["mode"], "bw": c["bw"], "name": c.get("name", "")}
                             for c in spec["channels"]()]
                    label = spec["label"]
                    if self.survey.active:
                        self.survey.stop(restore=False)
                else:
                    step = max(1000, int(sc["step"]))
                    n = int((sc["stop"] - sc["start"]) // step) + 1
                    if n > 20000:
                        raise ValueError("Range too large for step size")
                    chans = [{"freq": int(sc["start"] + i * step), "mode": sc["mode"], "bw": int(sc["bw"]), "name": ""}
                             for i in range(n)]
                    label = f"{sc['start'] / 1e6:.3f}–{sc['stop'] / 1e6:.3f} MHz"
                    if self.survey.active:
                        self.survey.stop(restore=False)
                self.scanner.start(chans, sc["hang"], sc["autorecord"], snr=msg.get("snr"), label=label,
                                   interval_ms=msg.get("interval_ms"), max_hold=msg.get("max_hold", 0),
                                   rec_audio=msg.get("rec_audio"), rec_iq=msg.get("rec_iq", False),
                                   identify=msg.get("identify", False))
                self.cfg.update("autoscan", {k: msg[k] for k in ("source", "preset", "name", "interval_ms", "max_hold",
                                                                 "rec_audio", "rec_iq", "identify", "snr", "hang")
                                             if k in msg})
            elif a == "stop":
                self.scanner.stop()
            elif a == "skip":
                self.scanner.skip()
        elif t == "survey":
            a = msg.get("action")
            if a == "start":
                self.survey.start(msg.get("preset", "all"), msg.get("thr", 10), msg.get("repeat", False),
                                  msg.get("custom"))
            elif a == "stop":
                self.survey.stop()
            elif a == "clear":
                self.survey.clear(msg.get("band"))
            elif a == "delete":
                self.survey.delete(msg.get("freq"))
            elif a == "load":
                if msg.get("replace"):
                    self.survey.found = {}
                for c in msg.get("items", []):
                    self.survey.found[int(c["freq"])] = dict(c)
                self.survey.save()
                self.survey.emit_channels(force=True)

    def _configure(self):
        s = self.sdr
        s.set_sample_rate(self.p["rate"])
        s.set_direct_sampling(self.p["direct"])
        s.set_ppm(self.p["ppm"])
        s.set_gain(self.p["gain"])
        s.set_bias_tee(self.p["biast"])
        s.set_center_freq(self.p["center"])
        s.reset_buffer()

    # ---------------------------------------------------------------- main loop
    def run(self):
        # a fresh worker (mode switch) - make sure every open page drops stale scan/survey state
        for m in self.hello_extra():
            self.hub.send_json(m)
        self.demod = Demodulator(self.p["rate"], self.p["mode"], self.p["bw"])
        self._ensure_in_band()
        while not self.stop_evt.is_set():
            try:
                self.sdr = RtlSdr(0)
                self.device = {"name": self.sdr.name, "tuner": self.sdr.tuner, "gains": self.sdr.gains,
                               "hf": bool(getattr(self.sdr, "hf", False))}
                self.hub.send_json({"t": "presets", "list": __import__("bands").preset_list(),
                                    "hf": self.hf_capable()})
                self.error = None
                self._configure()
                self.emit()
                self._loop()
            except (RtlSdrError, OSError) as e:
                self.error = str(e)
                self.device = None
                self.emit()
                self.stop_evt.wait(3)
            finally:
                if self.sdr:
                    try:
                        self.sdr.set_bias_tee(False)
                    except Exception:
                        pass
                    self.sdr.close()
                    self.sdr = None
        self.rec.stop()
        self.iqrec.stop()
        self.scanner.active = False
        if self.survey.active:
            self.survey.active = False
            self.survey.save()

    def _loop(self):
        hdr = struct.Struct("<BdIfB")
        while not self.stop_evt.is_set():
            while True:
                try:
                    msg = self.cmds.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._apply(msg)
                except (ValueError, KeyError, TypeError) as e:
                    self.hub.send_json({"t": "toast", "msg": str(e)})
                except RtlSdrError as e:
                    self.hub.send_json({"t": "toast", "msg": str(e)})

            iq = self.sdr.read(CHUNK)
            if self.skip > 0:
                self.skip -= 1
                continue

            pwr = self.spectrum.process(iq)
            if self.survey.active:
                # sweeping: no audio, just spectrum frames so the waterfall shows the sweep
                self.survey.on_chunk(pwr)
                db = 10 * np.log10(pwr + 1e-15)
                bins = np.clip((db + 127.5) * 2, 0, 255).astype(np.uint8)
                self.hub.send_bytes(hdr.pack(MSG_FFT, float(self.p["center"]), int(self.p["rate"]), -200.0, 0)
                                    + bins.tobytes())
                continue
            offset = self.p["freq"] - self.p["center"]
            audio, level = self.demod.process(iq, offset)
            self.level = level
            sq = self.p["squelch"]
            self.sq_open = level > (sq - 2.0 if self.sq_open else sq)
            self.scanner.on_chunk(pwr, level, self.sq_open)

            if not self.sq_open or self.scanner.muted():
                audio = np.zeros_like(audio)
            pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
            if self.rec.active:
                self.rec.write(pcm)
            if self.iqrec.active:
                self.iqrec.write(self.demod.if_out)

            db = 10 * np.log10(pwr + 1e-15)
            bins = np.clip((db + 127.5) * 2, 0, 255).astype(np.uint8)
            self.hub.send_bytes(
                hdr.pack(MSG_FFT, float(self.p["center"]), int(self.p["rate"]), float(level), int(self.sq_open))
                + bins.tobytes()
            )
            self.hub.send_bytes(bytes([MSG_AUDIO]) + pcm.tobytes())
