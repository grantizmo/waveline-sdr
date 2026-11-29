"""Signal identification ("what is this transmission?") from complex baseband I/Q.

Works on the 256 kHz channel recordings the radio makes (centred on the tuned frequency).
Measures power/burst structure, occupied bandwidth, envelope and FM statistics, then runs specific
detectors: LoRa chirps (Meshtastic), 4FSK with DMR/P25/NXDN sync words, 2FSK pagers (POCSAG sync),
AFSK tones (APRS, SAME), SSTV tones, CTCSS sub-tones, FM-broadcast pilot/RDS, AM carrier.
"""
import json
from pathlib import Path

import numpy as np
from scipy import signal

# ------------------------------------------------------------------ constants
DMR_SYNCS = {
    0x755FD7DF75F7: "DMR BS voice", 0xDFF57D75DF5D: "DMR BS data", 0x7F7D5DD57DFD: "DMR MS voice",
    0xD5D7F77FD757: "DMR MS data", 0x5D577F7757FF: "DMR direct TS1 voice", 0xF7FDD5DDFD55: "DMR direct TS1 data",
    0x7DFFD5F55D5F: "DMR direct TS2 voice", 0xD7557F5FF7F5: "DMR direct TS2 data",
}
P25_SYNC = 0x5575F5FF77FF
NXDN_FSW = 0xCDF59      # 20 bits
POCSAG_SYNC = 0x7CD215D8
CTCSS = [67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8, 97.4, 100.0, 103.5, 107.2, 110.9,
         114.8, 118.8, 123.0, 127.3, 131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9, 171.3,
         173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5, 203.5, 206.5, 210.7, 218.1, 225.7, 229.1,
         233.6, 241.8, 250.3, 254.1]
STD_BAUDS = [512, 1200, 1600, 2400, 3200, 3600, 4800, 6000, 9600]
MESH_PRESETS = {(500_000, 11): "LongTurbo", (500_000, 7): "ShortTurbo", (250_000, 11): "LongFast", (125_000, 11): "LongModerate", (125_000, 12): "LongSlow",
                (62_500, 12): "VeryLongSlow", (250_000, 10): "MediumSlow", (250_000, 9): "MediumFast",
                (250_000, 8): "ShortSlow", (250_000, 7): "ShortFast"}


# ------------------------------------------------------------------ file I/O
def load_iq(path, max_seconds=None):
    """cs16 file + .json sidecar -> (complex64, meta)."""
    path = Path(path)
    meta = json.loads(path.with_suffix(".json").read_text()) if path.with_suffix(".json").exists() else {}
    rate = int(meta.get("rate", 256000))
    count = -1 if not max_seconds else int(max_seconds * rate) * 2
    raw = np.fromfile(path, dtype=np.int16, count=count).astype(np.float32) / float(meta.get("scale", 16384))
    iq = (raw[0::2] + 1j * raw[1::2]).astype(np.complex64)
    meta.setdefault("rate", rate)
    return iq, meta


# ------------------------------------------------------------------ helpers
def _db(x):
    return 10 * np.log10(np.maximum(x, 1e-20))


def _bursts(pw, frame_s, thr):
    on = pw > thr
    out, start, gap = [], None, 0
    for i, v in enumerate(on):
        if v:
            if start is None:
                start = i
            gap = 0
        elif start is not None:
            gap += 1
            if gap * frame_s > 0.002:  # gaps under 2 ms don't split a burst
                out.append((start, i - gap + 1))
                start, gap = None, 0
    if start is not None:
        out.append((start, len(on) - gap))
    return [(a * frame_s, b * frame_s) for a, b in out if b > a]


def _fm(x, fs):
    return (np.angle(x[1:] * np.conj(x[:-1])) * fs / (2 * np.pi)).astype(np.float32)


def _shift(x, f, fs):
    return (x * np.exp(-2j * np.pi * f / fs * np.arange(len(x)))).astype(np.complex64)


def _kmeans1d(v, k, iters=25):
    c = np.quantile(v, (np.arange(k) + 0.5) / k)
    for _ in range(iters):
        lab = np.argmin(np.abs(v[:, None] - c[None, :]), axis=1)
        for j in range(k):
            if np.any(lab == j):
                c[j] = v[lab == j].mean()
    lab = np.argmin(np.abs(v[:, None] - c[None, :]), axis=1)
    within = sum(((v[lab == j] - c[j]) ** 2).sum() for j in range(k)) / len(v)
    return np.sort(c), within


def _bits_from_dibits(dibits):
    b = np.empty(len(dibits) * 2, np.uint8)
    b[0::2] = dibits >> 1
    b[1::2] = dibits & 1
    return b


def _search(bits, pattern, nbits, maxerr):
    """positions where the nbits-long pattern appears with <= maxerr bit errors."""
    if len(bits) < nbits:
        return []
    pat = np.array([(pattern >> (nbits - 1 - i)) & 1 for i in range(nbits)], np.uint8)
    win = np.lib.stride_tricks.sliding_window_view(bits, nbits)
    err = np.count_nonzero(win != pat, axis=1)
    return list(np.flatnonzero(err <= maxerr))


# ------------------------------------------------------------------ detectors
def detect_lora(x, fs):
    """Dechirp test over bandwidth/SF candidates. Returns best {bw, sf, score} or None."""
    best = None
    for bw in (250_000, 125_000, 62_500):
        if bw > fs * 0.98:
            continue
        for sf in range(7, 13):
            n = int(round((2 ** sf) * fs / bw))
            if len(x) < 3 * n:
                continue
            t = np.arange(n) / fs
            T = (2 ** sf) / bw
            up = np.exp(2j * np.pi * (-bw / 2 * t + bw / (2 * T) * t * t)).astype(np.complex64)
            k = min(24, len(x) // n)
            starts = np.linspace(0, len(x) - n, k).astype(int)
            seg = np.stack([x[s:s + n] for s in starts]) * np.conj(up)[None, :]
            P = np.abs(np.fft.fft(seg, axis=1)) ** 2
            ratio = P.max(axis=1) / (P.mean(axis=1) + 1e-20)
            score = float(np.median(ratio)) / max(np.log(n), 1.0)  # ~1 for noise
            if best is None or score > best["score"]:
                best = {"bw": bw, "sf": sf, "score": round(score, 1)}
    return best


def detect_symbol_rate(fd, fs):
    """Spectral line of |d/dt| of the FM-demod signal -> (baud, strength_db)."""
    g = np.abs(np.diff(fd))
    g = g - g.mean()
    n = min(len(g), 1 << 18)
    if n < 4096:
        return None, 0.0
    S = np.abs(np.fft.rfft(g[:n] * np.hanning(n))) ** 2
    f = np.fft.rfftfreq(n, 1 / fs)
    m = (f > 400) & (f < 12000)
    if not np.any(m):
        return None, 0.0
    i = np.flatnonzero(m)[np.argmax(S[m])]
    local = np.median(S[max(0, i - 400): i + 400]) + 1e-20
    strength = float(_db(S[i] / local))
    baud = float(f[i])
    snapped = min(STD_BAUDS, key=lambda b: abs(b - baud))
    if abs(snapped - baud) / snapped < 0.03:
        baud = snapped
    return baud, strength


def slice_symbols(fd, fs, baud):
    """Sample the FM-demod signal at the best symbol phase -> symbol values."""
    sps = fs / baud
    n = int(len(fd) / sps) - 1
    if n < 64:
        return None
    best, best_score = None, -1
    for ph in np.linspace(0, sps, 16, endpoint=False):
        idx = (ph + np.arange(n) * sps).astype(int)
        v = fd[idx]
        score = np.mean(np.abs(v - np.median(v)))
        if score > best_score:
            best, best_score = v, score
    return best


def analyze_4fsk(sym):
    """Map to dibits (+3:01, +1:00, -1:10, -3:11) and search DMR / P25 / NXDN syncs (both polarities)."""
    c, _ = _kmeans1d(sym, 4)
    th = [(c[0] + c[1]) / 2, (c[1] + c[2]) / 2, (c[2] + c[3]) / 2]
    out = {"levels_hz": [round(float(v)) for v in c]}
    for inv in (False, True):
        v = -sym if inv else sym
        lev = np.digitize(v, sorted([-t for t in th]) if inv else th)  # 0..3 low..high
        dib = np.array([3, 2, 0, 1], np.uint8)[lev]                    # -3:11 -1:10 +1:00 +3:01
        bits = _bits_from_dibits(dib)
        hits = {}
        for patt, name in DMR_SYNCS.items():
            pos = _search(bits, patt, 48, 4)
            if pos:
                hits[name] = pos
        p25 = _search(bits, P25_SYNC, 48, 4)
        nxdn = _search(bits, NXDN_FSW, 20, 1)
        if hits or p25 or len(nxdn) >= 2:
            out.update(inverted=inv, dmr=hits, p25=len(p25), nxdn=len(nxdn))
            ccs = []
            for name, pos in hits.items():
                if "data" in name:
                    for p in pos:
                        if p >= 10 and p + 58 <= len(bits):
                            st = np.concatenate([bits[p - 10:p], bits[p + 48:p + 58]])
                            ccs.append(int("".join(map(str, st[:4])), 2))
            if ccs:
                vals, cnt = np.unique(ccs, return_counts=True)
                out["color_code"] = int(vals[np.argmax(cnt)])
                out["cc_votes"] = int(cnt.max())
            return out
    out.update(dmr={}, p25=0, nxdn=0)
    return out


def detect_pocsag(sym):
    c, _ = _kmeans1d(sym, 2)
    thr = (c[0] + c[1]) / 2
    bits = (sym > thr).astype(np.uint8)
    n = len(_search(bits, POCSAG_SYNC, 32, 2)) + len(_search(1 - bits, POCSAG_SYNC, 32, 2))
    return n


def audio_tones(a, fs):
    """Dominant audio-band tones (after FM demod) -> list of (Hz, dB above median)."""
    n = min(len(a), 1 << 17)
    S = np.abs(np.fft.rfft(a[:n] * np.hanning(n))) ** 2
    f = np.fft.rfftfreq(n, 1 / fs)
    m = (f > 300) & (f < 3400)
    med = np.median(S[m]) + 1e-20
    out = []
    for target in (1200, 2200, 1562.5, 2083.3, 1500, 1900, 2300, 1100, 1300):
        k = np.argmin(np.abs(f - target))
        out.append((target, float(_db(S[max(0, k - 3): k + 4].max() / med))))
    return dict(out)


def detect_ctcss(fd, fs):
    """Sub-audible tone in FM audio (needs ~1 s+)."""
    d = int(fs // 2000)
    a = signal.decimate(fd, d, ftype="fir") if d > 1 else fd
    fs2 = fs / d
    if len(a) < fs2 * 0.8:
        return None
    b, aa = signal.butter(4, 280, fs=fs2)
    a = signal.filtfilt(b, aa, a)
    n = len(a)
    S = np.abs(np.fft.rfft(a * np.hanning(n), n=max(n, int(fs2 * 4)))) ** 2
    f = np.fft.rfftfreq(max(n, int(fs2 * 4)), 1 / fs2)
    m = (f > 60) & (f < 260)
    i = np.flatnonzero(m)[np.argmax(S[m])]
    strength = float(_db(S[i] / (np.median(S[m]) + 1e-20)))
    tone = min(CTCSS, key=lambda t: abs(t - f[i]))
    if strength > 15 and abs(tone - f[i]) < 1.2:
        return {"tone": tone, "strength_db": round(strength, 1)}
    return None


# ------------------------------------------------------------------ main
def classify(x, fs, meta=None):
    meta = meta or {}
    rep = {"type": "unknown", "label": "Unknown signal", "confidence": 0.0, "suggest": None,
           "measurements": {}, "notes": [], "candidates": []}
    M = rep["measurements"]
    x = np.asarray(x, np.complex64)
    if len(x) < fs * 0.05:
        rep.update(type="short", label="Recording too short to analyze")
        return rep
    M["duration_s"] = round(len(x) / fs, 2)

    # ---- spectrum first: the noise floor comes from the parts of the band the signal doesn't occupy,
    # which works for continuous transmissions too (a time-based floor would just measure the signal)
    # detrend=False: the default mean removal would delete a carrier sitting exactly on the tuned frequency
    f, P = signal.welch(x, fs, nperseg=4096, return_onesided=False, scaling="density", detrend=False)
    f, P = np.fft.fftshift(f), np.fft.fftshift(P)
    inband = np.abs(f) < 0.4 * fs  # the recording's edges are rolled off by the decimation filter
    nfloor = float(np.median(P[inband])) + 1e-20
    # bursty signals that fill the band (e.g. LoRa): take the floor from the quiet gaps instead
    fl0 = int(fs * 0.001)
    nf0 = len(x) // fl0
    pwf = np.mean(np.abs(x[: nf0 * fl0].reshape(nf0, fl0)) ** 2, axis=1)
    p10 = np.percentile(pwf, 10) + 1e-20
    t_snr = float(_db(np.percentile(pwf, 99) / p10))
    if t_snr > 6:
        quiet = np.repeat(pwf < p10 * 2, fl0)
        xq = x[: len(quiet)][quiet]
        if len(xq) > 8192:
            _, Pq = signal.welch(xq, fs, nperseg=4096, return_onesided=False, scaling="density", detrend=False)
            nfloor = min(nfloor, float(np.median(np.fft.fftshift(Pq)[inband])) + 1e-20)
    Psm = np.convolve(P, np.ones(9) / 9, "same")
    spec_snr = float(_db(Psm[inband].max() / nfloor))
    if spec_snr < 8 and t_snr < 6:
        M["snr_db"] = round(spec_snr, 1)
        rep.update(type="noise", label="No clear signal (noise)", confidence=0.7,
                   notes=["Nothing rises more than 8 dB above the noise floor."])
        return rep
    Pn = np.where(inband, np.maximum(P - 2 * nfloor, 0), 0)
    c = np.cumsum(Pn) / (Pn.sum() + 1e-20)
    lo, hi = f[np.searchsorted(c, 0.005)], f[min(len(f) - 1, np.searchsorted(c, 0.995))]
    obw = max(float(hi - lo), fs / 4096)
    centre = float(np.sum(f * Pn) / (Pn.sum() + 1e-20))
    M["occupied_bw_hz"] = int(obw)
    M["center_offset_hz"] = int(centre)
    pk = int(np.argmax(P))
    carrier_db = float(_db(P[pk] / (np.median(P[max(0, pk - 80): pk + 80]) + 1e-20)))

    # ---- power vs time inside the signal's channel -> bursts / duty cycle
    if obw < 0.8 * fs:
        cutc = max(obw * 0.6, 1500.0)
        bc, ac = signal.butter(4, min(cutc, fs * 0.45), fs=fs)
        xc = signal.lfilter(bc, ac, _shift(x, centre, fs))
        noise_c = nfloor * 2 * cutc          # noise power that passes the channel filter
    else:
        xc, noise_c = x, nfloor * fs
    fl = int(fs * 0.001)
    nfr = len(xc) // fl
    pw = np.mean(np.abs(xc[: nfr * fl].reshape(nfr, fl)) ** 2, axis=1)
    thr = noise_c * 4  # 6 dB above the in-channel noise
    act = pw > thr
    M["snr_db"] = round(float(_db(max(np.percentile(pw, 95) / noise_c - 1, 1e-3))), 1)
    bursts = _bursts(pw, 0.001, thr)
    on = np.repeat(act, fl)
    M["bursts"] = len(bursts)
    M["duty"] = round(float(np.mean(act)), 2)
    if M["duty"] > 0.97:
        M["continuous"] = True
    if bursts:
        durs = np.array([b - a for a, b in bursts])
        M["burst_ms_median"] = round(float(np.median(durs)) * 1000, 1)
        if len(bursts) > 2:
            starts = np.array([a for a, _ in bursts])
            M["burst_period_ms"] = round(float(np.median(np.diff(starts))) * 1000, 1)
    xa = x[: len(on)][on] if np.any(on) else x
    if len(xa) < fs * 0.02:
        xa = x

    # ---- LoRa chirps (Meshtastic etc.)
    if 30_000 < obw < 280_000:
        lora = detect_lora(xa, fs)
        if lora and lora["score"] > 6:
            preset = MESH_PRESETS.get((lora["bw"], lora["sf"]))
            M.update(lora_bw_hz=lora["bw"], lora_sf=lora["sf"], lora_score=lora["score"])
            rep.update(type="lora", confidence=min(0.98, 0.6 + lora["score"] / 100),
                       label=f"LoRa (SF{lora['sf']}, {lora['bw'] / 1000:g} kHz)" +
                             (f" — matches Meshtastic {preset}" if preset else ""),
                       suggest="mesh")
            if preset:
                rep["notes"].append(f"Bandwidth and spreading factor match the Meshtastic {preset} preset.")
            return rep

    # ---- wideband: FM broadcast or wideband digital
    if obw > 40_000:
        fd = _fm(_shift(xa, centre, fs), fs)
        n = min(len(fd), 1 << 18)
        S = np.abs(np.fft.rfft(fd[:n] * np.hanning(n))) ** 2
        ff = np.fft.rfftfreq(n, 1 / fs)
        def line(fr, w=150):
            k = np.argmin(np.abs(ff - fr))
            return float(_db(S[max(0, k - 3):k + 4].max() / (np.median(S[max(0, k - w):k + w]) + 1e-20)))
        pilot = line(19000)
        rds = float(_db(np.mean(S[(ff > 55500) & (ff < 58500)]) / (np.mean(S[(ff > 60000) & (ff < 63000)]) + 1e-20)))
        dev = float(np.percentile(np.abs(fd - np.median(fd)), 99))
        M.update(deviation_hz=int(dev), pilot_19k_db=round(pilot, 1), rds_57k_db=round(rds, 1))
        stereo = pilot > 15
        if dev > 25_000 or (stereo and dev > 8_000):
            label = "FM broadcast" + (" (stereo)" if stereo else " (mono)") + (" with RDS" if rds > 6 else "")
            rep.update(type="wfm", label=label, confidence=0.9 if stereo or dev > 40_000 else 0.7,
                       suggest="rds" if rds > 6 else "audio:WFM")
            return rep
        if obw < 80_000:
            pass  # not broadcast: fall through to the narrowband analysis below
        else:
            rep.update(type="wideband", label=f"Wideband signal (~{obw / 1000:.0f} kHz) — digital or data",
                       confidence=0.5, notes=["Too wide for voice; not FM broadcast. Could be a data link, "
                                              "digital TV/LTE edge, or a LoRa preset wider than the recording."])
            return rep

    # ---- narrowband: filter to the signal, measure envelope and FM
    xb = _shift(xa, centre, fs)
    cut = max(3000.0, min(obw * 0.65, 40_000.0))
    bf, af = signal.butter(6, cut, fs=fs)
    xb = signal.lfilter(bf, af, xb).astype(np.complex64)
    env = np.abs(xb)
    am_index = float(np.std(env) / (np.mean(env) + 1e-20))
    fd = _fm(xb, fs)
    b2, a2 = signal.butter(4, min(9000, cut), fs=fs)
    fd_f = signal.lfilter(b2, a2, fd)
    dev = float(np.percentile(np.abs(fd_f - np.median(fd_f)), 99))
    M.update(am_index=round(am_index, 2), deviation_hz=int(dev), carrier_db=round(carrier_db, 1))

    if obw < 600 and carrier_db > 25:
        rep.update(type="carrier", label="Unmodulated carrier / CW", confidence=0.7, suggest="audio:CW")
        return rep

    # amplitude modulation: envelope varies while the frequency barely moves
    if (am_index > 0.35 and dev < 2500) or (am_index > 0.08 and dev < 600):
        if carrier_db > 12:
            rep.update(type="am", label="AM voice/audio", confidence=0.75, suggest="audio:AM")
        else:
            rep.update(type="ssb", label="SSB voice (no carrier)", confidence=0.55, suggest="audio:USB",
                       notes=["Suppressed-carrier signal; try USB and LSB."])
        return rep

    # audio-tone data on FM (checked before FSK: AFSK tones also produce spectral lines)
    tones = audio_tones(fd_f, fs)
    if tones[1200] > 15 and tones[2200] > 12:
        rep.update(type="afsk", label="AFSK 1200 (APRS / packet radio)", confidence=0.8, suggest="aprs")
        return rep
    if tones[1562.5] > 15 and tones[2083.3] > 15:
        rep.update(type="same", label="SAME / EAS alert header", confidence=0.85, suggest="same")
        return rep

    # digital FSK?
    baud, line_db = detect_symbol_rate(fd_f, fs)
    M.update(symbol_rate=baud and round(baud), symbol_line_db=round(line_db, 1))
    # digital only at a standard symbol rate: tones in analog audio also make spectral lines
    if baud and baud in STD_BAUDS and line_db > 12:
        sym = slice_symbols(fd_f, fs, baud)
        if sym is not None:
            c2, w2 = _kmeans1d(sym, 2)
            c4, w4 = _kmeans1d(sym, 4)
            # true 4FSK has four roughly evenly spaced levels; a noisy 2FSK split into 4 has a big middle gap
            sp = np.diff(c4)
            even = sp.max() / max(sp.min(), 1e-9) < 2.2
            four = even and w4 / (w2 + 1e-9) < 0.5
            M["fsk_levels"] = 4 if four else 2
            if four:
                r = analyze_4fsk(sym)
                M["levels_hz"] = r.get("levels_hz")
                if r.get("dmr"):
                    kinds = sorted(r["dmr"], key=lambda k: -len(r["dmr"][k]))
                    tdma = M.get("burst_period_ms") and 50 < M["burst_period_ms"] < 70
                    label = "DMR (" + ", ".join(kinds[:2]) + ")"
                    if r.get("color_code") is not None:
                        label += f" · color code {r['color_code']}"
                        M["color_code"] = r["color_code"]
                    rep.update(type="dmr", label=label, confidence=0.95, suggest="dmr",
                               notes=[f"{sum(len(v) for v in r['dmr'].values())} DMR sync words found"
                                      + (" · TDMA 30 ms bursts (simplex/MS)" if tdma else "")])
                    return rep
                if r.get("p25"):
                    rep.update(type="p25", label="P25 Phase 1 (C4FM)", confidence=0.9, suggest="dmr",
                               notes=[f"{r['p25']} P25 frame syncs found"])
                    return rep
                if r.get("nxdn"):
                    rep.update(type="nxdn", label=f"NXDN ({'NXDN48' if baud == 2400 else 'NXDN96'})", confidence=0.85,
                               suggest="dmr", notes=[f"{r['nxdn']} NXDN frame syncs found"])
                    return rep
                guess = {4800: "DMR / P25 / NXDN96 (no sync found)", 2400: "NXDN48 / dPMR (no sync found)"}.get(
                    baud, f"4-level FSK at {baud:.0f} baud")
                rep.update(type="4fsk", label=guess, confidence=0.6, suggest="dmr",
                           notes=["4-level FSK found but no known sync word matched — signal may be weak or another system."])
                return rep
            # 2-level FSK
            n_sync = detect_pocsag(sym) if baud in (512, 1200, 2400) else 0
            if n_sync:
                rep.update(type="pocsag", label=f"POCSAG pager ({baud} baud)", confidence=0.95, suggest="pager",
                           notes=[f"{n_sync} POCSAG sync codewords found"])
            elif baud in (1600, 3200):
                rep.update(type="flex", label=f"FLEX pager ({baud} baud, likely)", confidence=0.6, suggest="pager")
            else:
                rep.update(type="2fsk", label=f"2-level FSK data ({baud:.0f} baud)", confidence=0.6,
                           suggest="pager" if baud in (512, 1200, 2400) else None)
            return rep

    # analog FM: SSTV / CTCSS
    if tones[1200] > 12 and sum(tones[t] > 10 for t in (1500, 1900, 2300)) >= 2 and M["duration_s"] > 3:
        rep.update(type="sstv", label="SSTV image (likely)", confidence=0.6, suggest="sstv")
        return rep
    ctcss = detect_ctcss(fd, fs)
    wide = dev > 3500
    label = ("NFM voice" if dev < 6000 else "FM voice (wide)")
    if ctcss:
        label += f" · CTCSS {ctcss['tone']} Hz"
        M["ctcss_hz"] = ctcss["tone"]
    rep.update(type="nfm", label=label, confidence=0.7 if dev > 800 else 0.45, suggest="audio:NFM",
               notes=[] if dev > 800 else ["Very low deviation; may be a quiet carrier or data."])
    if wide:
        rep["notes"].append(f"Peak deviation about {dev / 1000:.1f} kHz.")
    return rep


DTMF_LOW, DTMF_HIGH = (697, 770, 852, 941), (1209, 1336, 1477, 1633)
DTMF_KEYS = ["123A", "456B", "789C", "*0#D"]


def detect_dtmf(a, fs):
    """Decode DTMF digits from audio (Goertzel-style FFT per 40 ms frame)."""
    n = int(fs * 0.04)
    if len(a) < n:
        return ""
    digits, last, run = [], None, 0
    f = np.fft.rfftfreq(n, 1 / fs)
    idx = lambda hz: int(np.argmin(np.abs(f - hz)))
    for i in range(0, len(a) - n, n // 2):
        S = np.abs(np.fft.rfft(a[i:i + n] * np.hanning(n))) ** 2
        tot = S[(f > 300) & (f < 3400)].sum() + 1e-20
        lo = [S[idx(h) - 1: idx(h) + 2].sum() for h in DTMF_LOW]
        hi = [S[idx(h) - 1: idx(h) + 2].sum() for h in DTMF_HIGH]
        r, c = int(np.argmax(lo)), int(np.argmax(hi))
        ok = (lo[r] + hi[c]) / tot > 0.6 and min(lo[r], hi[c]) / max(lo[r], hi[c]) > 0.1
        key = DTMF_KEYS[r][c] if ok else None
        if key and key == last:
            run += 1
            if run == 1:
                digits.append(key)
        else:
            run = 0
        last = key
    return "".join(digits)


def classify_audio(a, fs):
    """What is in a demodulated audio recording? (APRS, SAME, SSTV, DTMF, pager / DMR data, voice, silence)."""
    rep = {"type": "unknown", "label": "Unknown audio", "confidence": 0.0, "suggest": None,
           "measurements": {}, "notes": [], "source": "audio"}
    M = rep["measurements"]
    a = np.asarray(a, np.float32)
    M["duration_s"] = round(len(a) / fs, 2)
    if len(a) < fs * 0.2:
        rep.update(type="short", label="Recording too short to analyze")
        return rep
    fr = int(fs * 0.02)
    rms = np.sqrt(np.mean(a[: len(a) // fr * fr].reshape(-1, fr) ** 2, axis=1))
    M["level_db"] = round(float(_db(np.percentile(rms, 95) ** 2)), 1)
    M["active"] = round(float(np.mean(rms > max(np.percentile(rms, 95) * 0.1, 1e-4))), 2)
    if np.percentile(rms, 95) < 0.005:  # below about -46 dBFS: closed squelch / background hiss only
        rep.update(type="silence", label="Silence (squelch closed)", confidence=0.8,
                   notes=["The recording is silent: the squelch was probably closed."])
        return rep
    act = np.repeat(rms > np.percentile(rms, 95) * 0.1, fr)
    xa = a[: len(act)][act] if act.any() else a
    tones = audio_tones(xa, fs)
    if tones[1200] > 15 and tones[2200] > 12:
        rep.update(type="afsk", label="AFSK 1200 (APRS / packet radio)", confidence=0.8, suggest="aprs")
        return rep
    if tones[1562.5] > 15 and tones[2083.3] > 15:
        rep.update(type="same", label="SAME / EAS alert header", confidence=0.85, suggest="same")
        return rep
    dt = detect_dtmf(a, fs)  # full audio: the gaps separate repeated digits (e.g. "555")
    if len(dt) >= 2:
        M["dtmf"] = dt
        rep.update(type="dtmf", label=f"DTMF tones: {dt}", confidence=0.85, suggest="dtmf")
        return rep
    if tones[1200] > 12 and sum(tones[t] > 10 for t in (1500, 1900, 2300)) >= 2 and M["duration_s"] > 3:
        rep.update(type="sstv", label="SSTV image (likely)", confidence=0.6, suggest="sstv")
        return rep
    baud, line_db = detect_symbol_rate(xa, fs)
    M.update(symbol_rate=baud and round(baud), symbol_line_db=round(line_db, 1))
    if baud and baud in STD_BAUDS and line_db > 15:
        sym = slice_symbols(xa, fs, baud)
        if sym is not None:
            c2, w2 = _kmeans1d(sym, 2)
            c4, w4 = _kmeans1d(sym, 4)
            sp = np.diff(c4)
            four = sp.max() / max(sp.min(), 1e-9) < 2.2 and w4 / (w2 + 1e-9) < 0.5
            M["fsk_levels"] = 4 if four else 2
            if four:
                r = analyze_4fsk(sym)
                if r.get("dmr"):
                    label = "DMR (" + ", ".join(sorted(r["dmr"])[:2]) + ")"
                    if r.get("color_code") is not None:
                        label += f" · color code {r['color_code']}"
                    rep.update(type="dmr", label=label, confidence=0.85, suggest="dmr")
                elif r.get("p25"):
                    rep.update(type="p25", label="P25 Phase 1", confidence=0.8, suggest="dmr")
                else:
                    rep.update(type="4fsk", label=f"4-level FSK data ({baud} baud) — DMR/P25/NXDN?", confidence=0.5,
                               suggest="dmr")
                rep["notes"].append("Digital voice recorded as audio decodes less reliably than from an I/Q capture.")
                return rep
            if baud in (512, 1200, 2400) and detect_pocsag(sym):
                rep.update(type="pocsag", label=f"POCSAG pager ({baud} baud)", confidence=0.9, suggest="pager")
            elif baud in (1600, 3200):
                rep.update(type="flex", label=f"FLEX pager ({baud} baud, likely)", confidence=0.6, suggest="pager")
            else:
                rep.update(type="2fsk", label=f"2-level FSK data ({baud} baud)", confidence=0.5, suggest="pager")
            return rep
    rep.update(type="voice", label="Voice / audio", confidence=0.6,
               notes=["Analog voice or programme audio; no data tones or digital modulation found."])
    return rep


def classify_file(path, max_seconds=60):
    iq, meta = load_iq(path, max_seconds)
    rep = classify(iq, meta.get("rate", 256000), meta)
    rep["file"] = Path(path).name
    return rep
