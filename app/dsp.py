"""DSP building blocks: stateful decimators, mixers and demodulators (numpy/scipy only)."""
import numpy as np
from scipy import signal

AUDIO_RATE = 32000
IF_RATE = 256000


def lowpass(ntaps, cutoff, fs):
    return signal.firwin(ntaps, cutoff, fs=fs, window=("kaiser", 7.0)).astype(np.float32)


class Decimator:
    """Polyphase-free stateful FIR decimator that only computes kept outputs."""

    def __init__(self, taps, factor, complex_=True):
        self.h = np.asarray(taps, dtype=np.float32)
        self.D = int(factor)
        self.dtype = np.complex64 if complex_ else np.float32
        self.hist = np.zeros(len(self.h) - 1, dtype=self.dtype)
        self.phase = 0

    def process(self, x):
        L = len(self.h)
        buf = np.concatenate([self.hist, x.astype(self.dtype, copy=False)])
        start = L - 1 + self.phase
        if len(buf) <= start:
            self.hist = buf[len(buf) - (L - 1):]
            self.phase = start - len(buf)
            return np.zeros(0, dtype=self.dtype)
        n_out = (len(buf) - 1 - start) // self.D + 1
        span = (n_out - 1) * self.D + 1
        y = np.zeros(n_out, dtype=self.dtype)
        for k, hk in enumerate(self.h):
            s = start - k
            y += hk * buf[s:s + span:self.D]
        self.phase = start + n_out * self.D - len(buf)
        self.hist = buf[len(buf) - (L - 1):]
        return y


class Mixer:
    """Phase-continuous complex frequency shifter."""

    def __init__(self, fs):
        self.fs = fs
        self.freq = None
        self.phase = 0.0
        self._n = None
        self._tab = None

    def process(self, x, freq):
        n = len(x)
        if freq == 0:
            return x
        if freq != self.freq or self._n != n:
            self.freq, self._n = freq, n
            self._tab = np.exp(1j * 2 * np.pi * freq / self.fs * np.arange(n)).astype(np.complex64)
        y = x * (self._tab * np.complex64(np.exp(1j * self.phase)))
        self.phase = (self.phase + 2 * np.pi * freq / self.fs * n) % (2 * np.pi)
        return y


class FMDiscriminator:
    def __init__(self):
        self.last = np.complex64(1)

    def process(self, x):
        if len(x) == 0:
            return np.zeros(0, np.float32)
        prev = np.concatenate([[self.last], x[:-1]])
        self.last = x[-1]
        return np.angle(x * np.conj(prev)).astype(np.float32)


class IIR:
    def __init__(self, b, a, dtype=np.float32):
        self.b, self.a = b, a
        self.zi = np.zeros(max(len(a), len(b)) - 1, dtype=np.complex128 if dtype == np.complex64 else np.float64)

    def process(self, x):
        if len(x) == 0:
            return x
        y, self.zi = signal.lfilter(self.b, self.a, x, zi=self.zi)
        return y.astype(x.dtype, copy=False)


class FIR:
    def __init__(self, taps, complex_=True):
        self.taps = taps
        self.zi = np.zeros(len(taps) - 1, dtype=np.complex128 if complex_ else np.float64)

    def process(self, x):
        if len(x) == 0:
            return x
        y, self.zi = signal.lfilter(self.taps, [1.0], x, zi=self.zi)
        return y.astype(x.dtype, copy=False)


class AGC:
    def __init__(self, target=0.35, attack=0.5, decay=0.02):
        self.gain = 1.0
        self.target, self.attack, self.decay = target, attack, decay

    def process(self, x):
        if len(x) == 0:
            return x
        peak = float(np.max(np.abs(x))) + 1e-9
        want = self.target / peak
        rate = self.attack if want < self.gain else self.decay
        self.gain += (want - self.gain) * rate
        self.gain = min(self.gain, 2000.0)
        return x * self.gain


MODES = {
    # name: default bandwidth (Hz)
    "WFM": 180000,
    "NFM": 12500,
    "AM": 10000,
    "USB": 2800,
    "LSB": 2800,
    "CW": 500,
}
EXTRA_MODES = {"DISC": 12500}  # internal-only modes used by data decoders


class Demodulator:
    """Complete receive chain: shift -> decimate to IF -> channel filter -> demod -> 32 kHz audio."""

    def __init__(self, fs, mode="NFM", bandwidth=None, deemph_us=50, audio_rate=AUDIO_RATE):
        self.fs = fs
        self.d1 = max(1, int(round(fs / IF_RATE)))
        self.if_rate = fs / self.d1
        self.mixer = Mixer(fs)
        self.dec1 = Decimator(lowpass(8 * self.d1 + 1, 105000, fs), self.d1)
        self.deemph_us = deemph_us
        self.target_audio = audio_rate
        self.mpx = None  # WFM: last block of FM multiplex at IF rate (for RDS)
        self.set_mode(mode, bandwidth)

    def set_mode(self, mode, bandwidth=None):
        mode = mode.upper()
        if mode not in MODES and mode not in EXTRA_MODES:
            mode = "NFM"
        self.mode = mode
        self.bw = int(bandwidth or MODES.get(mode) or EXTRA_MODES[mode])
        d2 = int(round(self.if_rate / self.target_audio))
        self.audio_rate = self.if_rate / d2
        alp = min(15000, 0.45 * self.audio_rate)  # anti-alias cutoff for the final decimation
        if mode == "WFM":
            self.bw = max(50000, min(self.bw, 200000))
            self.fm = FMDiscriminator()
            self.dec2 = Decimator(lowpass(8 * d2 * 2 + 1, alp, self.if_rate), d2, complex_=False)
            tau = self.deemph_us * 1e-6
            alpha = 1 - np.exp(-1 / (self.audio_rate * tau))
            self.post = IIR([alpha], [1, -(1 - alpha)])
            self.chan = None
        else:
            self.bw = max(200, min(self.bw, 30000))
            self.dec2 = Decimator(lowpass(8 * d2 * 2 + 1, alp, self.if_rate), d2)
            cutoff = min(self.bw / 2, 0.45 * self.audio_rate)
            self.chan = FIR(lowpass(129, cutoff, self.audio_rate))
            self.fm = FMDiscriminator()
            self.agc = AGC()
            self.dc = IIR([1, -1], [1, -0.995])
            self.ssb_mix = Mixer(self.audio_rate)
            self.ssb_out = Mixer(self.audio_rate)
            self.post = IIR(*signal.butter(2, 300, "highpass", fs=self.audio_rate)) if mode == "NFM" else None

    def process(self, iq, offset):
        """Returns (audio float32 @ ~32k, channel power dBFS)."""
        x = self.mixer.process(iq, -offset)
        x = self.dec1.process(x)
        self.if_out = x  # ~256 kHz complex channel centred on the tuned frequency (for I/Q recording)
        if self.mode == "WFM":
            level = 10 * np.log10(np.mean(np.abs(x) ** 2) + 1e-12)
            a = self.fm.process(x) * (self.if_rate / (2 * np.pi * 75000))
            self.mpx = a
            a = self.dec2.process(a)
            a = self.post.process(a)
            return a.astype(np.float32), level

        x = self.dec2.process(x)
        m = self.mode
        if m in ("USB", "LSB", "CW"):
            # move passband centre to DC, filter, move back and take the real part
            if m == "CW":
                centre, bfo = 0.0, 700.0
            else:
                centre = (self.bw / 2 + 150) * (1 if m == "USB" else -1)
                bfo = None
            x = self.ssb_mix.process(x, -centre)
            x = self.chan.process(x)
            level = 10 * np.log10(np.mean(np.abs(x) ** 2) + 1e-12)
            x = self.ssb_out.process(x, centre if bfo is None else bfo)
            a = self.agc.process(x.real.astype(np.float32))
            return a, level

        x = self.chan.process(x)
        level = 10 * np.log10(np.mean(np.abs(x) ** 2) + 1e-12)
        if m == "DISC":  # raw discriminator for digital-voice decoders (no filtering, no de-emphasis)
            return (self.fm.process(x) * (self.audio_rate / (2 * np.pi * 4000)) * 0.5).astype(np.float32), level
        if m == "NFM":
            a = self.fm.process(x) * (self.audio_rate / (2 * np.pi * 5000)) * 0.5
            a = self.post.process(a)
        else:  # AM
            a = self.dc.process(np.abs(x).astype(np.float32))
            a = self.agc.process(a)
        return a.astype(np.float32), level


class Spectrum:
    """Averaged power spectrum in dBFS, fftshifted."""

    def __init__(self, size=2048):
        self.set_size(size)

    def set_size(self, size):
        self.size = int(size)
        w = signal.windows.blackmanharris(self.size).astype(np.float32)
        self.win = w
        self.norm = float(np.sum(w) ** 2)
        self.enbw = float(self.size * np.sum(w.astype(np.float64) ** 2) / self.norm)

    def process(self, iq):
        n = self.size
        k = len(iq) // n
        if k == 0:
            return None
        k = min(k, 16)
        seg = iq[: k * n].reshape(k, n) * self.win
        p = np.mean(np.abs(np.fft.fft(seg, axis=1)) ** 2, axis=0) / self.norm
        return np.fft.fftshift(p)  # linear power
