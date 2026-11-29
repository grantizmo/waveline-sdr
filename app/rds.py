"""RDS / RBDS decoder working on the FM multiplex (output of the WFM discriminator).

57 kHz subcarrier -> baseband -> biphase matched filter -> bit timing (early/late) ->
differential detection -> 26-bit block sync (CRC-10 + offset words) -> groups.
Decodes PI (+ US call sign), PTY, PS (station name), RadioText, clock time.
"""
from datetime import datetime, timedelta, timezone

import numpy as np
from scipy import signal

from dsp import FIR, Decimator, Mixer, lowpass

BITRATE = 1187.5
POLY = 0x5B9
OFFSETS = {"A": 0x0FC, "B": 0x198, "C": 0x168, "C'": 0x350, "D": 0x1B4}
OFF_BY_VAL = {v: k for k, v in OFFSETS.items()}
NEXT = {"A": "B", "B": "C", "C": "D", "C'": "D", "D": "A"}

PTY_RBDS = ["None", "News", "Information", "Sports", "Talk", "Rock", "Classic Rock", "Adult Hits", "Soft Rock",
            "Top 40", "Country", "Oldies", "Soft", "Nostalgia", "Jazz", "Classical", "Rhythm and Blues",
            "Soft R&B", "Language", "Religious Music", "Religious Talk", "Personality", "Public", "College",
            "Spanish Talk", "Spanish Music", "Hip Hop", "", "", "Weather", "Emergency Test", "Emergency"]


def crc10(data16):
    r = data16 << 10
    for i in range(25, 9, -1):
        if r & (1 << i):
            r ^= POLY << (i - 10)
    return r & 0x3FF


def block_offset(word26):
    """Return offset name if the 26-bit word is a valid block, else None."""
    return OFF_BY_VAL.get((word26 & 0x3FF) ^ crc10(word26 >> 10))


def us_callsign(pi):
    """RBDS PI -> US call sign (4-letter K/W calls)."""
    if 4096 <= pi <= 21671:
        v, first = pi - 4096, "K"
    elif 21672 <= pi <= 39247:
        v, first = pi - 21672, "W"
    else:
        return None
    return first + "".join(chr(65 + x) for x in (v // 676, (v % 676) // 26, v % 26))


def _clean(chars):
    return "".join(c if 32 <= ord(c) < 127 else " " for c in chars)


class RdsDecoder:
    def __init__(self, fs, emit):
        self.emit = emit
        self.fs = fs
        self.mix = Mixer(fs)
        d = max(1, int(round(fs / 32000)))
        self.dec = Decimator(lowpass(8 * d + 1, 6000, fs), d)
        self.f2 = fs / d
        self.lp = FIR(signal.firwin(97, 2000, fs=self.f2, window=("kaiser", 6)).astype(np.float32))
        sp = self.f2 / BITRATE
        self.sp = sp
        n = int(round(sp))
        tmpl = np.where(np.arange(n) < sp / 2, 1.0, -1.0).astype(np.float32)
        self.mf = FIR(tmpl[::-1] / n)
        self.z = np.zeros(0, np.complex64)
        self.base = 0        # absolute index of self.z[0]
        self.pos = 8.0       # absolute (fractional) sample index of next bit centre
        self.prev = None
        self.reg = 0
        self.nbits = 0
        # block sync
        self.synced = False
        self.expect = None
        self.bitcount = 0
        self.cand = {}       # bit index -> offset name (for acquiring sync)
        self.good = self.bad = 0
        self.unsynced_bits = 0
        self.group = {}
        # decoded state
        self.pi = None
        self.ps = [" "] * 8
        self.ps_seen = set()
        self.rt = [" "] * 64
        self.rt_ab = None
        self.rt_seen = set()
        self.state = {}
        self.groups = 0

    # ------------------------------------------------------------- DSP
    def process(self, mpx):
        x = self.mix.process(mpx.astype(np.complex64), -57000.0)
        x = self.dec.process(x)
        x = self.lp.process(x)
        z = self.mf.process(x).astype(np.complex64)
        self.z = np.concatenate([self.z, z])
        sp, d = self.sp, 2.0
        end = self.base + len(self.z) - 2
        while self.pos + d < end:
            i = self.pos - self.base
            v = self._at(i)
            e = abs(self._at(i + d)) - abs(self._at(i - d))
            self.pos += 0.15 * e / (abs(v) + 1e-9) * d  # early/late timing correction
            if self.prev is not None:
                self._bit(1 if (v * np.conj(self.prev)).real < 0 else 0)
            self.prev = v
            self.pos += sp
        keep = max(0, int(self.pos - self.base) - 8)
        self.z = self.z[keep:]
        self.base += keep

    def _at(self, i):
        i0 = int(np.floor(i))
        if i0 < 0:
            i0, f = 0, 0.0
        else:
            f = i - i0
        if i0 + 1 >= len(self.z):
            return self.z[-1]
        return self.z[i0] * (1 - f) + self.z[i0 + 1] * f

    # ------------------------------------------------------------- blocks
    def _bit(self, b):
        self.reg = ((self.reg << 1) | b) & 0x3FFFFFF
        self.nbits += 1
        if not self.synced:
            self.unsynced_bits += 1
            if self.unsynced_bits > 400:  # stuck half a bit off? slip timing by half a bit
                self.pos += self.sp / 2
                self.unsynced_bits = 0
            if self.nbits < 26:
                return
            off = block_offset(self.reg)
            if off:
                prev = self.cand.get(self.nbits - 26)
                if prev and NEXT[prev] == ("C" if off == "C'" else off):
                    self.synced, self.expect, self.bitcount = True, NEXT[off], 0
                    self.good, self.bad = 2, 0
                    self.group = {}
                    self.unsynced_bits = 0
                    self._block(off, self.reg >> 10)
                    return
                self.cand[self.nbits] = off
                if len(self.cand) > 64:
                    for k in sorted(self.cand)[:-32]:
                        del self.cand[k]
            return
        self.bitcount += 1
        if self.bitcount < 26:
            return
        self.bitcount = 0
        off = block_offset(self.reg)
        want = self.expect
        ok = off == want or (want == "C" and off == "C'")
        if ok:
            self.good += 1
            self._block(off, self.reg >> 10)
        else:
            self.bad += 1
            self.group = {} if want == "A" else self.group
        self.expect = NEXT[want]
        if self.good + self.bad >= 50:
            if self.bad > 25:
                self.synced = False
                self.cand = {}
            self.good = self.bad = 0

    def _block(self, off, data):
        k = "C" if off == "C'" else off
        if k == "A":
            self.group = {"A": data}
            return
        if "A" not in self.group and k != "A":
            if k == "B":
                self.group = {"B": data}
            elif self.group:
                self.group[k] = data
            return
        self.group[k] = data
        if k == "D" and all(x in self.group for x in "ABCD"):
            self._group(self.group)
            self.group = {}

    # ------------------------------------------------------------- groups
    def _group(self, g):
        a, b, c, d = g["A"], g["B"], g["C"], g["D"]
        self.groups += 1
        gtype, ver = b >> 12, (b >> 11) & 1
        changes = {}
        if a != self.pi:
            self.pi = a
            changes["pi"] = f"{a:04X}"
            cs = us_callsign(a)
            if cs:
                changes["call"] = cs
        pty = (b >> 5) & 0x1F
        if self.state.get("pty") != PTY_RBDS[pty]:
            changes["pty"] = PTY_RBDS[pty]
        if gtype == 0:
            # stations often scroll text through PS: only accept 4 segments received in order 0,1,2,3
            seg = b & 3
            if seg == 0:
                self.ps_seen = set()
            if seg == len(self.ps_seen):
                self.ps[seg * 2: seg * 2 + 2] = [chr(d >> 8), chr(d & 0xFF)]
                self.ps_seen.add(seg)
                if seg == 3:
                    changes["ps"] = _clean(self.ps).strip()
                    self.ps_seen = set()
            else:
                self.ps_seen = set()
        elif gtype == 2:
            ab = (b >> 4) & 1
            if self.rt_ab is not None and ab != self.rt_ab:
                self.rt = [" "] * 64
                self.rt_seen = set()
            self.rt_ab = ab
            seg = b & 0xF
            if ver == 0:
                chars = [chr(c >> 8), chr(c & 0xFF), chr(d >> 8), chr(d & 0xFF)]
                self.rt[seg * 4: seg * 4 + 4] = chars
            else:
                chars = [chr(d >> 8), chr(d & 0xFF)]
                self.rt[seg * 2: seg * 2 + 2] = chars
            self.rt_seen.add(seg)
            text = "".join(self.rt)
            end = text.find("\r")
            done = end >= 0 and all(i in self.rt_seen for i in range(0, (end // (4 if ver == 0 else 2)) + 1))
            if done or len(self.rt_seen) == (16 if ver == 0 else 32):
                rt = _clean(text[: end if end >= 0 else 64]).strip()
                if rt:
                    changes["rt"] = rt
        elif gtype == 4 and ver == 0:
            mjd = ((b & 3) << 15) | (c >> 1)
            hour = ((c & 1) << 4) | (d >> 12)
            minute = (d >> 6) & 0x3F
            off = (d & 0x1F) * (-1 if d & 0x20 else 1) / 2
            try:
                y = int((mjd - 15078.2) / 365.25)
                m = int((mjd - 14956.1 - int(y * 365.25)) / 30.6001)
                day = mjd - 14956 - int(y * 365.25) - int(m * 30.6001)
                k = 1 if m in (14, 15) else 0
                utc = datetime(1900 + y + k, m - 1 - k * 12, day, hour, minute, tzinfo=timezone.utc)
                local = utc + timedelta(hours=off)
                changes["ct"] = local.strftime("%Y-%m-%d %H:%M") + f" (UTC{off:+g})"
            except (ValueError, OverflowError):
                pass
        new = {k: v for k, v in changes.items() if self.state.get(k) != v}
        if new:
            self.state.update(new)
            self.emit(dict(new, groups=self.groups))

    def stats(self):
        return {"synced": self.synced, "groups": self.groups}
