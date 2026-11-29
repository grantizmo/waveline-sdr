"""Minimal ctypes binding for librtlsdr (works with osmocom and rtl-sdr-blog builds)."""
import ctypes
import ctypes.util
import os
import queue
import threading
import time

import numpy as np

_lib = None
_ASYNC_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32, ctypes.c_void_p)
ASYNC_BUF = 65536 * 2  # bytes per async transfer (64k samples)


def _load():
    global _lib
    if _lib is not None:
        return _lib
    # Prefer the rtl-sdr-blog build in /usr/local (V4 support) over any distro librtlsdr
    names = ["/usr/local/lib/librtlsdr.so.0", "librtlsdr.so.0", "librtlsdr.so", "librtlsdr.dylib",
             "rtlsdr.dll", "librtlsdr.dll"]
    found = ctypes.util.find_library("rtlsdr")
    if found:
        names.insert(0, found)
    last = None
    for n in names:
        try:
            lib = ctypes.CDLL(n)
            break
        except OSError as e:  # pragma: no cover - platform dependent
            last = e
    else:
        raise OSError(f"librtlsdr not found ({last})")

    p = ctypes.c_void_p
    sig = {
        "rtlsdr_get_device_count": (ctypes.c_uint32, []),
        "rtlsdr_get_device_name": (ctypes.c_char_p, [ctypes.c_uint32]),
        "rtlsdr_get_device_usb_strings": (ctypes.c_int, [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p,
                                                         ctypes.c_char_p]),
        "rtlsdr_open": (ctypes.c_int, [ctypes.POINTER(p), ctypes.c_uint32]),
        "rtlsdr_close": (ctypes.c_int, [p]),
        "rtlsdr_set_center_freq": (ctypes.c_int, [p, ctypes.c_uint32]),
        "rtlsdr_get_center_freq": (ctypes.c_uint32, [p]),
        "rtlsdr_set_sample_rate": (ctypes.c_int, [p, ctypes.c_uint32]),
        "rtlsdr_set_tuner_gain_mode": (ctypes.c_int, [p, ctypes.c_int]),
        "rtlsdr_set_tuner_gain": (ctypes.c_int, [p, ctypes.c_int]),
        "rtlsdr_get_tuner_gains": (ctypes.c_int, [p, ctypes.POINTER(ctypes.c_int)]),
        "rtlsdr_get_tuner_type": (ctypes.c_int, [p]),
        "rtlsdr_set_agc_mode": (ctypes.c_int, [p, ctypes.c_int]),
        "rtlsdr_set_freq_correction": (ctypes.c_int, [p, ctypes.c_int]),
        "rtlsdr_set_direct_sampling": (ctypes.c_int, [p, ctypes.c_int]),
        "rtlsdr_reset_buffer": (ctypes.c_int, [p]),
        "rtlsdr_read_sync": (ctypes.c_int, [p, p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]),
    }
    for name, (res, args) in sig.items():
        fn = getattr(lib, name)
        fn.restype = res
        fn.argtypes = args
    lib.rtlsdr_read_async.restype = ctypes.c_int
    lib.rtlsdr_read_async.argtypes = [p, _ASYNC_CB, p, ctypes.c_uint32, ctypes.c_uint32]
    lib.rtlsdr_cancel_async.restype = ctypes.c_int
    lib.rtlsdr_cancel_async.argtypes = [p]
    if hasattr(lib, "rtlsdr_set_bias_tee"):
        lib.rtlsdr_set_bias_tee.restype = ctypes.c_int
        lib.rtlsdr_set_bias_tee.argtypes = [p, ctypes.c_int]
    _lib = lib
    return lib


TUNERS = {0: "unknown", 1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}

# uint16 (I,Q byte pair, little endian) -> complex64 lookup table
_LUT = None


def _lut():
    global _LUT
    if _LUT is None:
        idx = np.arange(65536, dtype=np.uint32)
        i = ((idx & 0xFF).astype(np.float32) - 127.4) / 128.0
        q = ((idx >> 8).astype(np.float32) - 127.4) / 128.0
        _LUT = (i + 1j * q).astype(np.complex64)
    return _LUT


class FakeSdr:
    """Simulated dongle for UI development (SDR_SIM=1): noise plus a few test transmitters."""

    SIGNALS = [  # (freq, kind, amplitude, duty period s)
        (100_100_000, "wfm", 0.2, 0), (100_700_000, "wfm", 0.08, 0),
        (145_500_000, "nfm", 0.05, 7), (145_612_500, "nfm", 0.03, 11), (146_025_000, "nfm", 0.04, 5),
        (121_500_000, "am", 0.05, 6),
    ]

    def __init__(self, index=0):
        self.name, self.tuner = "Simulated RTL-SDR", "R820T"
        self.gains = [0.0, 9.7, 19.7, 29.7, 38.6, 49.6]
        self.fs, self.fc, self.t = 2_048_000, 100_000_000, 0.0
        self.wall = time.time()

    def close(self): pass
    def set_sample_rate(self, hz): self.fs = int(hz)
    def set_center_freq(self, hz): self.fc = int(hz)
    def set_gain(self, db): pass
    def set_ppm(self, ppm): pass
    def set_direct_sampling(self, mode): pass
    def set_bias_tee(self, on): return True
    def reset_buffer(self): pass
    def flush(self): pass
    hf = True

    def read_raw(self, nbytes):
        x = self.read(nbytes // 2)
        b = np.empty(nbytes, np.uint8)
        b[0::2] = np.clip(x.real * 128 + 127.4, 0, 255)
        b[1::2] = np.clip(x.imag * 128 + 127.4, 0, 255)
        return b.tobytes()

    def read(self, n):
        dt = n / self.fs
        self.wall += dt
        lag = self.wall - time.time()
        if lag > 0:
            time.sleep(lag)
        else:
            self.wall = time.time()
        t = self.t + np.arange(n) / self.fs
        x = (np.random.randn(n) + 1j * np.random.randn(n)).astype(np.complex64) * 0.004
        for f, kind, amp, period in self.SIGNALS:
            off = f - self.fc
            if abs(off) > self.fs / 2:
                continue
            if period and (self.t % period) > period * 0.45:
                continue
            if kind == "wfm":
                ph = 2 * np.pi * off * t + 50000 / 440 * np.sin(2 * np.pi * 440 * t)
                x += amp * np.exp(1j * ph)
            elif kind == "nfm":
                ph = 2 * np.pi * off * t + 3000 / 800 * np.sin(2 * np.pi * 800 * t)
                x += amp * np.exp(1j * ph)
            else:
                x += amp * (1 + 0.6 * np.sin(2 * np.pi * 600 * t)) * np.exp(2j * np.pi * off * t)
        self.t += dt
        return x.astype(np.complex64)


R820T_GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0,
               29.7, 32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]


class RtlTcp:
    """Client for an rtl_tcp server (RTL_TCP=host:port). Same interface as RtlSdr."""

    def __init__(self, addr):
        import socket
        import struct
        self._struct = struct
        host, _, port = addr.rpartition(":")
        try:
            self.sock = socket.create_connection((host or "localhost", int(port or 1234)), timeout=5)
        except OSError as e:
            raise RtlSdrError(f"rtl_tcp {addr}: {e.strerror or e}") from None
        self.sock.settimeout(5)
        hdr = self._recv(12)
        if hdr[:4] != b"RTL0":
            self.close()
            raise RtlSdrError(f"rtl_tcp {addr}: not an rtl_tcp server")
        tuner, ngains = struct.unpack(">II", hdr[4:])
        self.tuner = TUNERS.get(tuner, "unknown")
        self.name = f"rtl_tcp {addr}"
        self.hf = tuner == 6  # R828D: almost always an RTL-SDR Blog V4
        self.gains = R820T_GAINS if tuner in (5, 6) else [round(i * 49.6 / max(ngains - 1, 1), 1) for i in range(ngains)]
        self.lut = _lut()

    def _recv(self, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            try:
                k = self.sock.recv_into(view[got:], n - got)
            except OSError as e:
                raise RtlSdrError(f"rtl_tcp connection lost ({e})") from None
            if k == 0:
                raise RtlSdrError("rtl_tcp server closed the connection")
            got += k
        return buf

    def _cmd(self, cmd, val):
        try:
            self.sock.sendall(self._struct.pack(">BI", cmd, int(val) & 0xFFFFFFFF))
        except OSError as e:
            raise RtlSdrError(f"rtl_tcp connection lost ({e})") from None

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def set_sample_rate(self, hz): self._cmd(0x02, hz)
    def set_center_freq(self, hz): self._cmd(0x01, hz)
    def set_ppm(self, ppm): self._cmd(0x05, ppm)
    def set_direct_sampling(self, mode): self._cmd(0x09, mode)
    def reset_buffer(self): pass
    def flush(self): pass

    def set_gain(self, db):
        if db is None:
            self._cmd(0x03, 0)
            self._cmd(0x08, 1)
        else:
            self._cmd(0x08, 0)
            self._cmd(0x03, 1)
            if self.gains:
                db = min(self.gains, key=lambda g: abs(g - db))
            self._cmd(0x04, round(db * 10))

    def set_bias_tee(self, on):
        self._cmd(0x0E, 1 if on else 0)
        return True

    def read_raw(self, nbytes):
        return self._recv(nbytes)

    def read(self, n_samples):
        raw = np.frombuffer(self._recv(n_samples * 2), dtype=np.uint16)
        return self.lut[raw]


def device_count():
    try:
        return int(_load().rtlsdr_get_device_count())
    except OSError:
        return 0


class RtlSdrError(RuntimeError):
    pass


class RtlSdr:
    def __new__(cls, index=0):
        if os.environ.get("SDR_SIM") == "1":
            return FakeSdr(index)
        if os.environ.get("RTL_TCP"):
            return RtlTcp(os.environ["RTL_TCP"])
        return super().__new__(cls)

    def __init__(self, index=0):
        self.lib = _load()
        if self.lib.rtlsdr_get_device_count() <= index:
            raise RtlSdrError("No RTL-SDR device found")
        self.dev = ctypes.c_void_p()
        r = self.lib.rtlsdr_open(ctypes.byref(self.dev), index)
        if r != 0:
            raise RtlSdrError(f"rtlsdr_open failed ({r}) - device busy or permission denied")
        name = self.lib.rtlsdr_get_device_name(index)
        self.name = name.decode(errors="replace") if name else "RTL-SDR"
        m, pr, sn = (ctypes.create_string_buffer(256) for _ in range(3))
        if self.lib.rtlsdr_get_device_usb_strings(index, m, pr, sn) == 0 and pr.value:
            self.name = f"{m.value.decode(errors='replace')} {pr.value.decode(errors='replace')}".strip()
        # RTL-SDR Blog V4 has a built-in HF upconverter (driver switches below 28.8 MHz)
        self.hf = "V4" in self.name
        self.tuner = TUNERS.get(self.lib.rtlsdr_get_tuner_type(self.dev), "unknown")
        n = self.lib.rtlsdr_get_tuner_gains(self.dev, None)
        arr = (ctypes.c_int * max(n, 1))()
        self.lib.rtlsdr_get_tuner_gains(self.dev, arr)
        self.gains = [arr[i] / 10.0 for i in range(max(n, 0))]
        self.lut = _lut()
        self._thread = None
        self._pending = bytearray()
        self._stream_rc = 0
        self.dropped = 0

    def close(self):
        if self.dev:
            if self._thread:
                self.lib.rtlsdr_cancel_async(self.dev)
                self._thread.join(timeout=3)
                self._thread = None
            self.lib.rtlsdr_close(self.dev)
            self.dev = None

    def set_sample_rate(self, hz):
        if self.lib.rtlsdr_set_sample_rate(self.dev, int(hz)) != 0:
            raise RtlSdrError("set_sample_rate failed")

    def set_center_freq(self, hz):
        if self.lib.rtlsdr_set_center_freq(self.dev, int(hz)) != 0:
            raise RtlSdrError(f"Cannot tune to {hz/1e6:.3f} MHz")

    def set_gain(self, db):
        """db=None -> automatic gain."""
        if db is None:
            self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 0)
            self.lib.rtlsdr_set_agc_mode(self.dev, 1)
        else:
            self.lib.rtlsdr_set_agc_mode(self.dev, 0)
            self.lib.rtlsdr_set_tuner_gain_mode(self.dev, 1)
            if self.gains:
                db = min(self.gains, key=lambda g: abs(g - db))
            self.lib.rtlsdr_set_tuner_gain(self.dev, int(round(db * 10)))

    def set_ppm(self, ppm):
        self.lib.rtlsdr_set_freq_correction(self.dev, int(ppm))  # returns -2 if unchanged

    def set_direct_sampling(self, mode):
        self.lib.rtlsdr_set_direct_sampling(self.dev, int(mode))

    def set_bias_tee(self, on):
        if hasattr(self.lib, "rtlsdr_set_bias_tee"):
            self.lib.rtlsdr_set_bias_tee(self.dev, 1 if on else 0)
            return True
        return False

    def reset_buffer(self):
        if not self._thread:
            self.lib.rtlsdr_reset_buffer(self.dev)

    # --- gapless streaming: librtlsdr async reader thread -> queue -> read()
    def _start_stream(self):
        self._q = queue.Queue(maxsize=96)  # ~6 s at 2 MS/s
        self._cb = _ASYNC_CB(self._on_data)
        self.lib.rtlsdr_reset_buffer(self.dev)

        def run():
            self._stream_rc = self.lib.rtlsdr_read_async(self.dev, self._cb, None, 12, ASYNC_BUF)
            self._q.put(None)  # wake up a waiting reader

        self._thread = threading.Thread(target=run, daemon=True, name="rtlsdr-async")
        self._thread.start()

    def _on_data(self, buf, n, ctx):
        data = ctypes.string_at(buf, n)
        try:
            self._q.put_nowait(data)
        except queue.Full:
            self.dropped += 1

    def flush(self):
        """Discard buffered samples (e.g. after a long processing pause)."""
        self._pending = bytearray()
        if self._thread:
            while True:
                try:
                    if self._q.get_nowait() is None:
                        self._q.put(None)
                        break
                except queue.Empty:
                    break

    def read_raw(self, nbytes):
        if not self._thread:
            self._start_stream()
        while len(self._pending) < nbytes:
            try:
                data = self._q.get(timeout=3)
            except queue.Empty:
                raise RtlSdrError("No samples from device - unplugged?") from None
            if data is None:
                self._q.put(None)
                raise RtlSdrError(f"Device stream stopped ({self._stream_rc}) - unplugged?")
            self._pending += data
        out = bytes(self._pending[:nbytes])
        del self._pending[:nbytes]
        return out

    def read(self, n_samples):
        raw = np.frombuffer(self.read_raw(n_samples * 2), dtype=np.uint16)
        return self.lut[raw]
