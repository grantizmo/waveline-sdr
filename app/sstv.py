"""Live SSTV decoder: VIS header detection + timing-based line decoding.

Supports Martin M1/M2, Scottie S1/S2/DX, Robot 36/72 and PD 50/90/120/160/180/240/290.
Input is demodulated audio (USB on HF, FM on VHF) at any sample rate. The SDR's crystal clock keeps
timing accurate, so lines are read by time from the end of the VIS code; each line's sync pulse is
also located to correct for transmitter clock error (slant).
"""
import io
import time

import numpy as np

from dsp import FIR, FMDiscriminator, Mixer, lowpass

# name: (vis, kind, width, lines, timing...)  all times in ms
MODES = {
    44: dict(name="Martin M1", kind="martin", w=320, h=256, sync=4.862, porch=0.572, ch=146.432, sep=0.572),
    40: dict(name="Martin M2", kind="martin", w=320, h=256, sync=4.862, porch=0.572, ch=73.216, sep=0.572),
    60: dict(name="Scottie S1", kind="scottie", w=320, h=256, sync=9.0, porch=1.5, ch=138.240, sep=1.5),
    56: dict(name="Scottie S2", kind="scottie", w=320, h=256, sync=9.0, porch=1.5, ch=88.064, sep=1.5),
    76: dict(name="Scottie DX", kind="scottie", w=320, h=256, sync=9.0, porch=1.5, ch=345.600, sep=1.5),
    8: dict(name="Robot 36", kind="robot36", w=320, h=240, sync=9.0, porch=3.0, y=88.0, sep=4.5, porch2=1.5, c=44.0),
    12: dict(name="Robot 72", kind="robot72", w=320, h=240, sync=9.0, porch=3.0, y=138.0, sep=4.5, porch2=1.5, c=69.0),
    93: dict(name="PD 50", kind="pd", w=320, h=256, px=0.286),
    99: dict(name="PD 90", kind="pd", w=320, h=256, px=0.532),
    95: dict(name="PD 120", kind="pd", w=640, h=496, px=0.190),
    98: dict(name="PD 160", kind="pd", w=512, h=400, px=0.382),
    96: dict(name="PD 180", kind="pd", w=640, h=496, px=0.286),
    97: dict(name="PD 240", kind="pd", w=640, h=496, px=0.382),
    94: dict(name="PD 290", kind="pd", w=800, h=616, px=0.286),
}


def _line_ms(m):
    k = m["kind"]
    if k == "martin":
        return m["sync"] + m["porch"] + 3 * m["ch"] + 3 * m["sep"]
    if k == "scottie":
        return 3 * m["sep"] + 3 * m["ch"] + m["sync"]  # sep G sep B sync porch R  (porch == sep)
    if k == "robot36":
        return m["sync"] + m["porch"] + m["y"] + m["sep"] + m["porch2"] + m["c"]
    if k == "robot72":
        return m["sync"] + m["porch"] + m["y"] + 2 * (m["sep"] + m["porch2"] + m["c"])
    if k == "pd":
        return 20.0 + 2.080 + 4 * m["px"] * m["w"]
    raise ValueError(k)


def yuv_to_rgb(y, ry, by):
    y, cr, cb = y.astype(np.float32), ry.astype(np.float32) - 128, by.astype(np.float32) - 128
    r = y + 1.402 * cr
    g = y - 0.344136 * cb - 0.714136 * cr
    b = y + 1.772 * cb
    return np.clip(np.stack([r, g, b], -1), 0, 255).astype(np.uint8)


class SstvDecoder:
    def __init__(self, fs, emit, save):
        self.fs = fs
        self.emit = emit          # emit(dict) -> UI events
        self.save = save          # save(png_bytes, mode_name) -> url
        self.mix = Mixer(fs)
        self.lp = FIR(lowpass(65, 1000, fs))
        self.fm = FMDiscriminator()
        self.f = np.zeros(0, np.float32)   # instantaneous frequency (Hz)
        self.base = 0                      # absolute index of self.f[0]
        self.n_in = 0
        self.mode = None
        self.img = None
        self.line = 0
        self.t_img = 0.0
        self.t_last_push = 0.0
        self.vis_scan_from = 0
        self.lines_done = 0

    # ---------------------------------------------------------------- input
    def process(self, audio):
        z = self.lp.process(self.mix.process(audio.astype(np.complex64), -1700.0))
        f = 1700.0 + self.fm.process(z) * self.fs / (2 * np.pi)
        self.f = np.concatenate([self.f, f.astype(np.float32)])
        self.n_in += len(f)
        if self.mode is None:
            self._find_vis()
        else:
            self._decode_lines()
            if self.mode is not None and self.n_in - self.vis_scan_from > self.fs * 1.0:
                self._find_vis(during_image=True)
        keep_from = self._keep_from()
        drop = keep_from - self.base
        if drop > 0:
            self.f = self.f[drop:]
            self.base += drop

    def _keep_from(self):
        if self.mode is None:
            return max(self.base, self.n_in - int(self.fs * 1.2))
        return min(self.t_img_line_start(self.line) - int(self.fs * 0.05), self.n_in - int(self.fs * 1.2))

    def _seg(self, a, b):
        """mean frequency over absolute sample range [a, b)"""
        a, b = int(a) - self.base, int(b) - self.base
        if a < 0 or b > len(self.f) or b <= a:
            return None
        return float(np.mean(self.f[a:b]))

    # ---------------------------------------------------------------- VIS
    def _find_vis(self, during_image=False):
        """Leader 1900 Hz (300 ms) · break 1200 (10 ms) · leader 1900 (300 ms) · start 1200 (30 ms) ·
        8 bits LSB first, 30 ms each (1100 = 1, 1300 = 0, even parity) · stop 1200 (30 ms)."""
        fs = self.fs
        step = int(fs * 0.010)
        n = len(self.f) // step
        if n < 60:
            return
        f10 = self.f[: n * step].reshape(n, step).mean(axis=1)
        start = max(0, (self.vis_scan_from - self.base) // step)
        for i in range(max(start, 20), n - 30):
            # start bit at i..i+3 preceded by >=200 ms leader
            if not (abs(f10[i] - 1200) < 60 and abs(f10[i + 1] - 1200) < 60):
                continue
            lead = f10[i - 20:i - 1]
            if np.mean(np.abs(lead - 1900) < 80) < 0.85:
                continue
            # refine the start-bit edge to the sample
            j0 = (i - 1) * step
            seg = self.f[j0: j0 + 3 * step]
            edge = j0 + int(np.argmax(np.abs(seg - 1200) < 80))
            bits, ok = [], True
            for k in range(8):
                v = self._seg(self.base + edge + int(fs * (0.030 * (k + 1) + 0.008)),
                              self.base + edge + int(fs * (0.030 * (k + 2) - 0.008)))
                if v is None:
                    return  # need more data
                if abs(v - 1100) < 70:
                    bits.append(1)
                elif abs(v - 1300) < 70:
                    bits.append(0)
                else:
                    ok = False
                    break
            if not ok:
                continue
            stop = self._seg(self.base + edge + int(fs * 0.272), self.base + edge + int(fs * 0.292))
            if stop is None:
                return
            code = sum(b << k for k, b in enumerate(bits[:7]))
            parity_ok = (sum(bits[:7]) % 2) == bits[7]
            if abs(stop - 1200) > 80 or not parity_ok or code not in MODES:
                if parity_ok:
                    self.emit({"event": "info", "msg": f"VIS code {code} (unsupported mode)"})
                self.vis_scan_from = self.base + (i + 3) * step
                continue
            self._begin(MODES[code], self.base + edge + int(fs * 0.300))
            return
        self.vis_scan_from = self.base + max(0, n - 40) * step

    # ---------------------------------------------------------------- image
    def _begin(self, mode, t0):
        if self.mode is not None and self.lines_done > 8:
            self._finish(partial=True)
        self.mode = mode
        self.t0 = t0
        self.line = 0
        self.lines_done = 0
        self.ofs = 0.0  # sync-tracking correction (samples)
        self.line_s = _line_ms(mode) * self.fs / 1000
        if mode["kind"] == "scottie":
            self.t0 += mode["sync"] * self.fs / 1000  # Scottie sends one extra sync pulse before line 0
        h = mode["h"]
        self.img = np.zeros((h, mode["w"], 3), np.uint8)
        self.chroma = None
        self.t_img = time.time()
        self.vis_scan_from = self.n_in
        self.emit({"event": "start", "mode": mode["name"], "w": mode["w"], "h": h})

    def t_img_line_start(self, k):
        if self.mode is None:
            return self.n_in
        return int(self.t0 + k * self.line_s + self.ofs)

    def _rows_per_tx_line(self):
        return 2 if self.mode["kind"] == "pd" else 1

    def _pixels(self, start, dur_ms, w):
        """sample w pixels spread over dur_ms starting at absolute sample 'start'."""
        a = int(start) - self.base
        n = dur_ms * self.fs / 1000
        b = a + int(n)
        if a < 0 or b > len(self.f):
            return None
        seg = self.f[a:b]
        edges = np.linspace(0, len(seg), w + 1).astype(int)
        cs = np.concatenate([[0], np.cumsum(seg, dtype=np.float64)])
        cnt = np.maximum(edges[1:] - edges[:-1], 1)
        mean = (cs[edges[1:]] - cs[edges[:-1]]) / cnt
        return np.clip((mean - 1500) / 800 * 255, 0, 255).astype(np.uint8)

    def _track_sync(self, k):
        """nudge timing so the 1200 Hz sync pulse lines up (slant correction)."""
        m = self.mode
        if m["kind"] == "scottie":
            sync_at = self.t_img_line_start(k) + (2 * m["sep"] + 2 * m["ch"]) * self.fs / 1000
            sync_len = m["sync"]
        else:
            sync_at = self.t_img_line_start(k)
            sync_len = 20.0 if m["kind"] == "pd" else m["sync"]
        # first lines: wide search to lock on (transmitters differ on e.g. Scottie's leading sync); then track
        locking = k < 3
        win = int(self.fs * (0.015 if locking else 0.004))
        a = int(sync_at - win) - self.base
        L = int(sync_len * self.fs / 1000)
        b = a + L + 2 * win
        if a < 0 or b > len(self.f):
            return
        is_sync = (np.abs(self.f[a:b] - 1200) < 100).astype(np.float32)
        score = np.convolve(is_sync, np.ones(L), "valid")
        if score.max() < 0.6 * L:
            return
        best = int(np.argmax(score)) - win
        self.ofs += (1.0 if locking else 0.2) * best

    def _decode_lines(self):
        m = self.mode
        while self.mode is not None:
            end = self.t_img_line_start(self.line + 1)
            if end + int(self.fs * 0.01) > self.n_in:
                return
            self._track_sync(self.line)
            s = self.t_img_line_start(self.line)
            ms = self.fs / 1000
            w, k = m["w"], m["kind"]
            row = self.line * self._rows_per_tx_line()
            try:
                if k == "martin":
                    p = s + (m["sync"] + m["porch"]) * ms
                    g = self._pixels(p, m["ch"], w); p += (m["ch"] + m["sep"]) * ms
                    b = self._pixels(p, m["ch"], w); p += (m["ch"] + m["sep"]) * ms
                    r = self._pixels(p, m["ch"], w)
                    self.img[row] = np.stack([r, g, b], -1)
                elif k == "scottie":
                    p = s + m["sep"] * ms
                    g = self._pixels(p, m["ch"], w); p += (m["ch"] + m["sep"]) * ms
                    b = self._pixels(p, m["ch"], w); p += (m["ch"] + m["sync"] + m["porch"]) * ms
                    r = self._pixels(p, m["ch"], w)
                    self.img[row] = np.stack([r, g, b], -1)
                elif k == "robot36":
                    p = s + (m["sync"] + m["porch"]) * ms
                    y = self._pixels(p, m["y"], w); p += m["y"] * ms
                    sep = self._seg(p + 0.5 * ms, p + m["sep"] * ms - 0.5 * ms)
                    p += (m["sep"] + m["porch2"]) * ms
                    c = self._pixels(p, m["c"], w)
                    is_by = sep is not None and sep > 1900  # 2300 Hz separator = B-Y line, 1500 = R-Y
                    if self.chroma is None:
                        self.chroma = {"ry": np.full(w, 128, np.uint8), "by": np.full(w, 128, np.uint8)}
                    self.chroma["by" if is_by else "ry"] = c
                    self.img[row] = yuv_to_rgb(y, self.chroma["ry"], self.chroma["by"])
                    if row > 0 and is_by:  # refresh previous line with this pair's chroma
                        prev_y = self._ycache
                        self.img[row - 1] = yuv_to_rgb(prev_y, self.chroma["ry"], self.chroma["by"])
                    self._ycache = y
                elif k == "robot72":
                    p = s + (m["sync"] + m["porch"]) * ms
                    y = self._pixels(p, m["y"], w); p += (m["y"] + m["sep"] + m["porch2"]) * ms
                    ry = self._pixels(p, m["c"], w); p += (m["c"] + m["sep"] + m["porch2"]) * ms
                    by = self._pixels(p, m["c"], w)
                    self.img[row] = yuv_to_rgb(y, ry, by)
                else:  # PD: Y(even) R-Y B-Y Y(odd)
                    p = s + (20.0 + 2.080) * ms
                    ch = m["px"] * w
                    y0 = self._pixels(p, ch, w); p += ch * ms
                    ry = self._pixels(p, ch, w); p += ch * ms
                    by = self._pixels(p, ch, w); p += ch * ms
                    y1 = self._pixels(p, ch, w)
                    self.img[row] = yuv_to_rgb(y0, ry, by)
                    if row + 1 < m["h"]:
                        self.img[row + 1] = yuv_to_rgb(y1, ry, by)
            except (TypeError, ValueError):
                pass  # a segment wasn't available (shouldn't happen) - leave the line black
            self.line += 1
            self.lines_done += 1
            total = m["h"] // self._rows_per_tx_line()
            now = time.time()
            if now - self.t_last_push > 1.5:
                self.t_last_push = now
                self.emit({"event": "progress", "mode": m["name"], "line": self.line, "lines": total,
                           "png": self._png(rows=row + self._rows_per_tx_line())})
            if self.line >= total:
                self._finish()
                return

    def _png(self, rows=None, full=False):
        from PIL import Image
        img = self.img if (full or rows is None) else self.img[:max(1, rows)]
        buf = io.BytesIO()
        Image.fromarray(img).save(buf, format="PNG", optimize=False)
        return buf.getvalue()

    def _finish(self, partial=False):
        m = self.mode
        png = self._png(full=True)
        url = self.save(png, m["name"])
        self.emit({"event": "done", "mode": m["name"], "partial": partial, "url": url,
                   "seconds": round(time.time() - self.t_img, 1)})
        self.mode = None
        self.img = None
        self.vis_scan_from = self.n_in
