"""Decode stored I/Q captures later (no dongle needed): analysis, audio, RDS, pagers/APRS/SAME, DMR (with keys),
Meshtastic (with keys), rtl_433 sensors, SSTV. Jobs run in threads and stream events to the browser."""
import io
import json
import re
import subprocess
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np
from scipy import signal

import analysis
import mesh
from config import DATA_DIR
from dsp import Demodulator

IQ_DIR = DATA_DIR / "iq"
OUT_DIR = IQ_DIR / "derived"
DMR_FLAGS = {"aes": "-H", "bp": "-b", "hytera_bp": "-H", "rc4": "-1", "tyt_bp": "-2", "tyt_ap": "-!", "tyt_ep": "-5"}
LORA_PRESETS = {k: v for k, v in mesh.PRESETS.items()}

KINDS = {
    "analyze": "Identify signal",
    "audio": "Listen (demodulate to audio)",
    "rds": "FM RDS",
    "pager": "Pagers (POCSAG/FLEX)",
    "aprs": "APRS",
    "same": "NOAA SAME alerts",
    "dmr": "DMR / P25 / NXDN (dsd-fme)",
    "mesh": "Meshtastic / LoRa",
    "ism": "Sensors (rtl_433)",
    "sstv": "SSTV image",
}


AUDIO_KINDS = {
    "analyze": "Identify signal",
    "sstv": "SSTV image",
    "pager": "Pagers (POCSAG/FLEX)",
    "aprs": "APRS",
    "same": "NOAA SAME alerts",
    "dtmf": "DTMF tones",
    "dmr": "DMR / P25 (best effort from audio)",
}
REC_DIR = DATA_DIR / "recordings"


def safe_audio(name):
    p = (REC_DIR / name).resolve()
    if p.parent != REC_DIR.resolve() or p.suffix != ".wav" or not p.exists():
        raise ValueError("No such recording")
    return p


def load_wav(path, max_seconds=600):
    with wave.open(str(path)) as w:
        rate, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(min(w.getnframes(), int(rate * max_seconds)))
    if sw != 2:
        raise ValueError("Only 16-bit WAV recordings are supported")
    a = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return a, rate


def resample(a, rate, target):
    if int(rate) == int(target):
        return a
    g = np.gcd(int(rate), int(target))
    return signal.resample_poly(a, int(target) // g, int(rate) // g).astype(np.float32)


_CMAP_STOPS = [(0, (7, 8, 5)), (0.22, (22, 27, 12)), (0.42, (62, 80, 22)), (0.58, (107, 142, 35)),
               (0.74, (189, 196, 98)), (0.88, (236, 214, 140)), (1, (255, 250, 232))]


def _cmap():
    x = np.linspace(0, 1, 256)
    out = np.zeros((256, 3), np.uint8)
    for c in range(3):
        out[:, c] = np.interp(x, [s[0] for s in _CMAP_STOPS], [s[1][c] for s in _CMAP_STOPS])
    return out


def spectrogram_png(path, kind, width=1400, height=260):
    """Time-frequency picture of a recording (time left->right), cached next to the decoded outputs."""
    from PIL import Image
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{path.stem}_spec.png"
    if out.exists() and out.stat().st_mtime >= path.stat().st_mtime:
        return out
    if kind == "iq":
        x, meta = analysis.load_iq(path, max_seconds=600)
        fs, nfft, two_sided = meta.get("rate", 256000), 512, True
    else:
        x, fs = load_wav(path)
        nfft, two_sided = 512, False
    if len(x) < nfft * 4:
        x = np.concatenate([x, np.zeros(nfft * 4, x.dtype)])
    cols = min(width, max(1, len(x) // nfft))
    seg = len(x) // cols
    win = np.hanning(nfft).astype(np.float32)
    img = np.zeros((cols, nfft if two_sided else nfft // 2), np.float32)
    for i in range(cols):
        chunk = x[i * seg: i * seg + seg]
        k = max(1, len(chunk) // nfft)
        blocks = chunk[: k * nfft].reshape(k, nfft) * win
        P = np.mean(np.abs(np.fft.fft(blocks, axis=1)) ** 2, axis=0)
        img[i] = np.fft.fftshift(P) if two_sided else P[: nfft // 2]
    db = 10 * np.log10(img + 1e-12)
    lo, hi = np.percentile(db, 25) - 3, np.percentile(db, 99.7) + 2
    v = np.clip((db - lo) / (hi - lo + 1e-9) * 255, 0, 255).astype(np.uint8)
    rgb = _cmap()[v.T[::-1]]  # rows = frequency (high at top), columns = time
    Image.fromarray(rgb).resize((width, height), Image.BILINEAR).save(out)
    return out


def safe_iq(name):
    p = (IQ_DIR / name).resolve()
    if p.parent != IQ_DIR.resolve() or p.suffix != ".cs16" or not p.exists():
        raise ValueError("No such recording")
    return p


def demod_audio(iq, fs, mode, bw=None, rate=32000):
    d = Demodulator(fs, mode, bw, audio_rate=rate)
    out, mpx = [], []
    for i in range(0, len(iq), 65536):
        a, _ = d.process(iq[i:i + 65536], 0)
        out.append(a)
        if d.mpx is not None:
            mpx.append(d.mpx)
    return np.concatenate(out) if out else np.zeros(0, np.float32), d.audio_rate, (np.concatenate(mpx) if mpx else None), d


def write_wav(path, audio, rate):
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(round(rate)))
        w.writeframes(pcm.tobytes())


def dsd_summary(text):
    """Condense dsd-fme output into what the signal is: system, colour code, talkgroup, IDs, alias, encryption."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    out = {"system": None, "cc": None, "tg": None, "src": None, "alias": None, "encryption": None,
           "call": None, "mode": None, "syncs": 0, "nac": None}
    cc_votes = {}
    for line in text.splitlines():
        if "Sync:" in line:
            m = re.search(r"Sync:\s*[+-]?(DMR|P25p?\w*|NXDN\w*|X2-TDMA|YSF|DSTAR|dPMR|EDACS|M17)", line)
            if m and m[1] != "X2-TDMA":
                out["syncs"] += 1
                out["system"] = out["system"] or m[1].replace("P25p1", "P25 Phase 1").replace("P25p2", "P25 Phase 2")
            if "MS/DM" in line or "DM MODE" in line:
                out["mode"] = "simplex (direct mode)"
            elif "BS" in line and "DMR" in line:
                out["mode"] = out["mode"] or "repeater"
            m = re.search(r"Color Code=(\d+)", line)
            if m:
                cc_votes[int(m[1])] = cc_votes.get(int(m[1]), 0) + 1
        m = re.search(r"TGT=(\d+)\s+SRC=(\d+)\s*(.*)", line)
        if m:
            out["tg"], out["src"] = int(m[1]), int(m[2])
            call = m[3].strip()
            if call:
                out["call"] = call
        m = re.search(r"Talker Alias:\s*(.+?)\s*$", line)
        if m:
            out["alias"] = m[1]
        m = re.search(r"NAC:?\s*0?x?([0-9A-Fa-f]{3})\b", line)
        if m and m[1] != "000":
            out["nac"] = m[1].upper()
        m = re.search(r"ALG ID:\s*(\w+);\s*KEY ID:\s*(\w+)", line)
        if m:
            alg = re.search(r"\b(AES-?256|AES-?128|ARC4|RC4|DES-?\w*|TYT\w*)\b", line)
            name = alg[1].replace("AES256", "AES-256").replace("AES128", "AES-128") if alg else \
                {"25": "AES-256", "24": "AES-128", "21": "ARC4 (Motorola EP)", "22": "DES"}.get(m[1].lstrip("0x"), "encrypted")
            out["encryption"] = f"{name} (ALG 0x{m[1]}, key ID {m[2]})"
        elif "Encrypted" in line and not out["encryption"]:
            out["encryption"] = "encrypted"
    if cc_votes:
        out["cc"] = max(cc_votes, key=cc_votes.get)
    if out["system"]:
        bits = [out["system"] + (f" {out['mode']}" if out["mode"] else "")]
        if out["cc"] is not None:
            bits.append(f"color code {out['cc']}")
        if out["tg"] is not None:
            bits.append(f"TG {out['tg']} from {out['src']}")
        if out["alias"]:
            bits.append(f"alias “{out['alias']}”")
        if out["encryption"]:
            bits.append(out["encryption"])
        out["label"] = " · ".join(bits)
    return out


def dsd_probe(a48, seconds=15):
    """Quick dsd-fme pass over 48 kHz discriminator-style audio; returns dsd_summary or None."""
    a48 = a48[: int(48000 * seconds)]
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "p.wav"
        write_wav(src, a48, 48000)
        try:
            p = subprocess.run(["dsd-fme", "-fa", "-i", str(src), "-o", "null"], capture_output=True, timeout=90, cwd=tmp)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None
    s = dsd_summary((p.stdout + p.stderr).decode("utf-8", "replace"))
    # analog voice can produce the odd chance sync: insist on decoded fields, or a lot of syncs
    decoded = any(s.get(k) is not None for k in ("tg", "src", "alias", "nac")) or (s.get("cc") is not None and s["syncs"] >= 3)
    return s if s["system"] and (decoded or s["syncs"] >= 10) else None


def apply_probe(rep, s, from_audio):
    """Upgrade an analysis report with what dsd-fme found."""
    t = {"DMR": "dmr", "P25 Phase 1": "p25", "P25 Phase 2": "p25"}.get(s["system"], "nxdn" if "NXDN" in (s["system"] or "") else "4fsk")
    M = rep.setdefault("measurements", {})
    for k in ("cc", "tg", "src", "alias", "encryption"):
        if s.get(k) is not None:
            M["color_code" if k == "cc" else k] = s[k]
    rep.update(type=t, label=s["label"], confidence=0.9 if s["syncs"] >= 4 else 0.7, suggest="dmr")
    notes = [f"Confirmed by the DMR/P25 decoder ({s['syncs']} sync words)."]
    if s.get("encryption"):
        notes.append("The voice is encrypted: decode with the key to hear it.")
    if from_audio:
        notes.append("Recorded as audio; an I/Q capture decodes more reliably.")
    rep["notes"] = notes
    return rep


def identify_iq(iq, fs, meta=None):
    """Signal checker for I/Q, confirmed with dsd-fme for narrowband signals that may be digital voice."""
    rep = analysis.classify(iq[: int(fs * 60)], fs, meta or {})
    bw = (rep.get("measurements") or {}).get("occupied_bw_hz") or 0
    if rep["type"] in ("nfm", "4fsk", "2fsk", "dmr", "p25", "nxdn", "unknown") and bw < 30_000:
        a, rate, _, _ = demod_audio(iq[: int(fs * 15)], fs, "DISC", 12500, rate=48000)
        s = dsd_probe(resample(a, rate, 48000))
        if s:
            rep = apply_probe(rep, s, from_audio=False)
    return rep


class Jobs:
    def __init__(self, hub, cfg):
        self.hub, self.cfg = hub, cfg
        self.jobs = {}

    def start(self, file, kind, opts=None):
        audio = str(file or "").endswith(".wav")
        kinds = AUDIO_KINDS if audio else KINDS
        if kind not in kinds:
            raise ValueError("That decoder needs an I/Q capture; it can't work from demodulated audio"
                             if audio and kind in KINDS else "Unknown decoder")
        path = safe_audio(file) if audio else safe_iq(file)
        jid = f"{int(time.time() * 1000)}"
        job = {"t": "job", "id": jid, "file": file, "kind": kind, "label": kinds[kind], "status": "running",
               "events": [], "result": None, "error": None, "started": time.time()}
        self.jobs[jid] = job
        self._send(job)
        target = self._run_audio if audio else self._run
        threading.Thread(target=target, args=(job, path, opts or {}), daemon=True).start()
        return jid

    # ---------------------------------------------------------------- audio recordings
    def _run_audio(self, job, path, opts):
        try:
            a, rate = load_wav(path)
            getattr(self, "_a_" + job["kind"])(job, path, a, rate, opts)
            job["status"] = "done"
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)
        job["elapsed"] = round(time.time() - job["started"], 1)
        self._send(job)

    def _confirm_audio_data(self, rep, a, rate):
        """Tone detectors can be fooled by music: only keep a data verdict if a real decoder agrees."""
        mods = {"afsk": ["-a", "AFSK1200"], "same": ["-a", "EAS"], "dtmf": ["-a", "DTMF"],
                "pocsag": ["-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400"], "flex": ["-a", "FLEX"]}.get(rep["type"])
        if not mods:
            return rep
        out = self._mm_audio(None, a[: int(rate * 120)], rate, mods)
        got = [ln for ln in out.splitlines() if re.match(r"^(AFSK1200|EAS|DTMF|POCSAG\d+|FLEX)", ln)]
        if rep["type"] == "dtmf":
            digits = "".join(re.findall(r"DTMF:\s*(\S)", out))
            if len(digits) >= 2:
                rep["label"] = f"DTMF tones: {digits}"
                rep["measurements"]["dtmf"] = digits
                return rep
            got = []
        if got:
            rep["notes"] = rep.get("notes", []) + [f"Confirmed: the decoder read {len(got)} message(s)."]
            return rep
        was = rep["label"]
        rep.update(type="voice", label="Voice / audio", confidence=0.5, suggest=None,
                   notes=[f"Tones resembling {was.split(' (')[0].split(':')[0]} were present, but nothing decodable — probably music or speech."])
        return rep

    def _a_analyze(self, job, path, a, rate, opts):
        rep = analysis.classify_audio(a, rate)
        rep = self._confirm_audio_data(rep, a, rate)
        if rep["type"] in ("voice", "unknown", "4fsk", "2fsk", "dmr", "p25"):
            # digital voice often survives only well enough for the real decoder to spot it
            s = dsd_probe(resample(a, rate, 48000))
            if s:
                rep = apply_probe(rep, s, from_audio=True)
        job["result"] = rep
        side = path.with_suffix(".json")
        try:
            meta = json.loads(side.read_text()) if side.exists() else {}
        except ValueError:
            meta = {}
        meta["analysis"] = rep
        side.write_text(json.dumps(meta, indent=1))

    def _mm_audio(self, job, a, rate, mods):
        pcm = (np.clip(resample(a, rate, 22050), -1, 1) * 32767).astype(np.int16).tobytes()
        out = subprocess.run(["multimon-ng", "-q", "-t", "raw"] + mods + ["-"], input=pcm, capture_output=True,
                             timeout=600).stdout.decode("utf-8", "replace")
        return out

    def _a_mm(self, job, a, rate, mods):
        from data import DataWorker
        sink = _EventSink(lambda ev: self._event(job, ev))
        for line in self._mm_audio(job, a, rate, mods).splitlines():
            DataWorker._parse_multimon(sink, line)
        job["result"] = {"decoded": len(job["events"])}

    def _a_pager(self, job, path, a, rate, opts):
        self._a_mm(job, a, rate, ["-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400", "-a", "FLEX"])

    def _a_aprs(self, job, path, a, rate, opts):
        self._a_mm(job, a, rate, ["-a", "AFSK1200"])

    def _a_same(self, job, path, a, rate, opts):
        self._a_mm(job, a, rate, ["-a", "EAS"])

    def _a_dtmf(self, job, path, a, rate, opts):
        out = self._mm_audio(job, a, rate, ["-a", "DTMF"])
        digits = "".join(re.findall(r"DTMF:\s*(\S)", out)) or analysis.detect_dtmf(a, rate)
        if digits:
            self._event(job, {"event": "dtmf", "digits": digits})
        job["result"] = {"digits": digits}

    def _a_sstv(self, job, path, a, rate, opts):
        from sstv import SstvDecoder
        OUT_DIR.mkdir(parents=True, exist_ok=True)

        def save(png, name):
            out = OUT_DIR / f"{path.stem}_sstv_{name.replace(' ', '')}_{len(job['events'])}.png"
            out.write_bytes(png)
            return f"/api/iq/out/{out.name}"
        dec = SstvDecoder(rate, lambda ev: ev.get("event") != "progress" and self._event(
            job, {k: v for k, v in ev.items() if k != "png"}), save)
        for i in range(0, len(a), 4096):
            dec.process(a[i:i + 4096])
        dec.process(np.zeros(int(rate * 2), np.float32))
        job["result"] = {"images": [e["url"] for e in job["events"] if e.get("url")]}

    def _a_dmr(self, job, path, a, rate, opts):
        self._run_dsd(job, path, resample(a, rate, 48000), opts)

    def _send(self, job):
        self.hub.send_json(dict(job, events=job["events"][-200:]))

    def _event(self, job, ev):
        job["events"].append(dict(ev, ts=time.time()))
        if len(job["events"]) % 5 == 1:
            self._send(job)

    def _run(self, job, path, opts):
        try:
            iq, meta = analysis.load_iq(path, max_seconds=opts.get("max_seconds", 300))
            fs = meta.get("rate", 256000)
            getattr(self, "_" + job["kind"])(job, path, iq, fs, meta, opts)
            job["status"] = "done"
        except Exception as e:  # report, never crash the server
            job["status"] = "error"
            job["error"] = str(e)
        job["elapsed"] = round(time.time() - job["started"], 1)
        self._send(job)

    # ---------------------------------------------------------------- decoders
    def _analyze(self, job, path, iq, fs, meta, opts):
        rep = identify_iq(iq, fs, meta)
        job["result"] = rep
        meta["analysis"] = rep
        path.with_suffix(".json").write_text(json.dumps(meta, indent=1))

    def _audio(self, job, path, iq, fs, meta, opts):
        mode = opts.get("mode") or meta.get("mode") or "NFM"
        a, rate, _, _ = demod_audio(iq, fs, mode, opts.get("bw"))
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"{path.stem}_{mode}.wav"
        write_wav(out, a, rate)
        job["result"] = {"audio": f"/api/iq/out/{out.name}", "mode": mode, "seconds": round(len(a) / rate, 1)}

    def _rds(self, job, path, iq, fs, meta, opts):
        from rds import RdsDecoder
        _, _, mpx, d = demod_audio(iq, fs, "WFM")
        if mpx is None:
            raise ValueError("no FM multiplex")
        dec = RdsDecoder(d.if_rate, lambda ev: self._event(job, dict(ev, event="rds")))
        for i in range(0, len(mpx), 32768):
            dec.process(mpx[i:i + 32768])
        job["result"] = {"groups": dec.groups}

    def _multimon(self, job, iq, fs, mods, bw=16000):
        a, rate, _, _ = demod_audio(iq, fs, "NFM", bw, rate=32000)
        a = signal.resample_poly(a, 441, 640) if abs(rate - 32000) < 1 else signal.resample(a, int(len(a) * 22050 / rate))
        pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes()
        out = subprocess.run(["multimon-ng", "-q", "-t", "raw"] + mods + ["-"], input=pcm, capture_output=True,
                             timeout=600).stdout.decode("utf-8", "replace")
        from data import DataWorker
        sink = _EventSink(lambda ev: self._event(job, ev))
        for line in out.splitlines():
            DataWorker._parse_multimon(sink, line)
        job["result"] = {"decoded": len(job["events"])}

    def _pager(self, job, path, iq, fs, meta, opts):
        self._multimon(job, iq, fs, ["-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400", "-a", "FLEX"])

    def _aprs(self, job, path, iq, fs, meta, opts):
        self._multimon(job, iq, fs, ["-a", "AFSK1200"])

    def _same(self, job, path, iq, fs, meta, opts):
        self._multimon(job, iq, fs, ["-a", "EAS"], bw=12500)

    def _dmr(self, job, path, iq, fs, meta, opts):
        a, rate, _, _ = demod_audio(iq, fs, "DISC", 12500, rate=48000)
        a = signal.resample_poly(a, 48000, int(round(rate))) if abs(rate - 48000) > 1 else a
        self._run_dsd(job, path, a, opts)

    def _run_dsd(self, job, path, a, opts):
        """dsd-fme on 48 kHz discriminator-style audio (from I/Q, or a recording as a best effort)."""
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "disc.wav"
            write_wav(src, a, 48000)
            voice = OUT_DIR / f"{path.stem}_voice.wav"
            cmd = ["dsd-fme", "-fa", "-i", str(src), "-o", "null", "-w", str(voice)]
            kt, key = opts.get("key_type"), (opts.get("key") or "").strip()
            if kt in DMR_FLAGS and key:
                cmd += [DMR_FLAGS[kt], key]
            p = subprocess.run(cmd, capture_output=True, timeout=900, cwd=tmp)
        text = re.sub(r"\x1b\[[0-9;]*m", "", (p.stdout + p.stderr).decode("utf-8", "replace"))
        summ = dsd_summary(text)
        if summ["system"]:
            self._event(job, {"event": "dmr_summary", **summ, "text": summ["label"]})
        seen = set()
        for line in text.splitlines():
            ev = {}
            for k, pat in (("tg", r"(?:TGT|TG|Talkgroup)[=: ]+(\d+)"), ("src", r"(?:SRC|Source)[=: ]+(\d+)"),
                           ("cc", r"(?:Color Code|CC)[=: ]+(\d+)"), ("slot", r"(?:Slot|TS)\s*([12])"),
                           ("nac", r"NAC[=: ]+([0-9A-Fa-f]+)")):
                m = re.search(pat, line)
                if m:
                    ev[k] = m[1]
            low = line.lower()
            if ev or any(w in low for w in ("encrypt", "alias", "gps", "text message")):
                sig = (ev.get("tg"), ev.get("src"), ev.get("cc"), "encrypt" in low)
                if sig not in seen:
                    seen.add(sig)
                    self._event(job, {"event": "dmr", **ev, "text": line.strip()[:240]})
        res = {"lines": len(text.splitlines()), "summary": summ}
        if voice.exists() and voice.stat().st_size > 1000:
            res["audio"] = f"/api/iq/out/{voice.name}"
        if summ.get("encryption") and not opts.get("key"):
            res["note"] = f"Voice is encrypted ({summ['encryption']}). Enter the key and decode again to hear it."
        job["result"] = res

    def _mesh(self, job, path, iq, fs, meta, opts):
        preset = opts.get("preset")
        an = meta.get("analysis") or {}
        m = an.get("measurements", {})
        if preset in LORA_PRESETS:
            _, bw, sf, cr = LORA_PRESETS[preset]
        elif m.get("lora_bw_hz"):
            bw, sf = int(m["lora_bw_hz"]), int(m["lora_sf"])
            cr = next((p[3] for p in LORA_PRESETS.values() if p[1] == bw and p[2] == sf), 5)
        else:
            _, bw, sf, cr = LORA_PRESETS["LONG_FAST"]
        if bw > fs * 0.98:
            raise ValueError(f"{bw / 1000:g} kHz LoRa (ShortTurbo / LongTurbo) is wider than this {fs / 1000:g} kHz "
                             "recording, so it can't be decoded from it. Use the live Data page for Turbo presets.")
        os_ = 4 if bw >= 125_000 else 8
        target = bw * os_
        g = np.gcd(int(target), int(fs))
        x = signal.resample_poly(iq, int(target // g), int(fs // g)).astype(np.complex64)
        # keys: configured Meshtastic channels + one supplied for this job
        chans = []
        for c in (self.cfg.get("data").get("mesh") or {}).get("channels", []):
            try:
                chans.append({"name": c["name"], "key": mesh.parse_key(c["key"])})
            except ValueError:
                pass
        if opts.get("key"):
            chans.insert(0, {"name": opts.get("channel") or "LongFast", "key": mesh.parse_key(opts["key"])})
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "x.cf32"
            np.concatenate([x, np.zeros(int(target), np.complex64)]).tofile(f)
            with open(f, "rb") as fin:
                p = subprocess.run(["/usr/bin/python3", str(Path(__file__).parent / "lora_rx.py"), "--rate", str(target),
                                    "--bw", str(bw), "--sf", str(sf), "--cr", str(cr - 4), "--throttle"],
                                   stdin=fin, capture_output=True, timeout=900)
        pending, frames, bad = None, 0, 0
        for line in p.stdout.decode("utf-8", "replace").splitlines():
            line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            if line.startswith("rx msg:"):
                pending = bytes(int(t, 16) for t in line[7:].split(",") if t.strip())
            elif "CRC" in line and pending is not None:
                frames += 1
                if "invalid" in line:
                    bad += 1
                else:
                    self._event(job, {"event": "mesh", **mesh.parse_packet(pending, chans)})
                pending = None
        job["result"] = {"frames": frames, "crc_errors": bad, "bw": bw, "sf": sf}

    def _ism(self, job, path, iq, fs, meta, opts):
        p = subprocess.run(["rtl_433", "-r", f"cs16:{path}", "-s", str(fs), "-F", "json", "-M", "level"],
                           capture_output=True, timeout=600)
        for line in p.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("{"):
                d = json.loads(line)
                d.pop("time", None)
                self._event(job, {"event": "sensor", "model": d.pop("model", "device"),
                                  **{k: v for k, v in d.items() if not isinstance(v, (list, dict))}})
        job["result"] = {"decoded": len(job["events"])}

    def _sstv(self, job, path, iq, fs, meta, opts):
        from sstv import SstvDecoder
        mode = opts.get("mode") or ("USB" if meta.get("freq", 1e9) < 30e6 else "NFM")
        a, rate, _, _ = demod_audio(iq, fs, mode, None if mode != "NFM" else 16000)
        OUT_DIR.mkdir(parents=True, exist_ok=True)

        def save(png, name):
            out = OUT_DIR / f"{path.stem}_sstv_{name.replace(' ', '')}_{len(job['events'])}.png"
            out.write_bytes(png)
            return f"/api/iq/out/{out.name}"
        dec = SstvDecoder(rate, lambda ev: ev.get("event") != "progress" and self._event(
            job, {k: v for k, v in ev.items() if k != "png"}), save)
        for i in range(0, len(a), 4096):
            dec.process(a[i:i + 4096])
        dec.process(np.zeros(int(rate * 2), np.float32))
        job["result"] = {"images": [e["url"] for e in job["events"] if e.get("url")]}


class _EventSink:
    """Lets DataWorker's multimon parser run outside a worker."""

    def __init__(self, emit):
        self.emit = emit
        self.stats = {}
        self.dmr = {}
