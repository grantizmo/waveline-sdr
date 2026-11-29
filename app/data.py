"""Data mode: one worker owns the dongle and runs a single decoder.

audio decoders : SDR -> demodulator -> audio -> (multimon-ng | dsd-fme | SSTV)    + audio to the browser
mpx decoder    : SDR -> WFM discriminator -> FM multiplex -> RDS                 + audio to the browser
iq decoders    : SDR -> raw I/Q -> (rtl_433 | nrsc5 | LoRa/Meshtastic flowgraph)
"""
import base64
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np

import mesh
from config import DATA_DIR
from dsp import Demodulator, Spectrum
from rds import RdsDecoder
from rtlsdr import RtlSdr, RtlSdrError
from sstv import SstvDecoder

IMG_DIR = DATA_DIR / "images"
NODES_FILE = DATA_DIR / "mesh_nodes.json"
_nodes_lock = threading.Lock()


def load_nodes():
    """Meshtastic nodes heard so far (kept across restarts so the map remembers where nodes were)."""
    try:
        d = json.loads(NODES_FILE.read_text())
        return {n["id"]: n for n in d if isinstance(n, dict) and n.get("id")}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def save_nodes(nodes):
    with _nodes_lock:
        tmp = NODES_FILE.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(list(nodes.values())))
            tmp.replace(NODES_FILE)
        except OSError:
            pass
MSG_FFT, MSG_AUDIO = 1, 2
CHUNK = 65536

DECODERS = {
    "rds": dict(label="FM radio data (RDS)", kind="mpx", rate=2_048_000, audio=32000, mode="WFM", bw=180000,
                freq=100_300_000, hint="Station name, song/radio text, call sign and clock from FM stations.",
                presets=[]),
    "hd": dict(label="HD Radio (FM / AM)", kind="iq", rate=1_488_375, freq=100_300_000, tool="nrsc5",
               hint="Digital sidebands on HD stations: station name, artist/title, album art, logos.",
               presets=[]),
    "same": dict(label="NOAA weather alerts (SAME)", kind="audio", rate=2_116_800, audio=22050, mode="NFM",
                 bw=12500, freq=162_550_000, tool="multimon-ng",
                 hint="Emergency alert headers on NOAA Weather Radio (sent with warnings and weekly tests).",
                 presets=[[162_550_000, "WX1 162.550"], [162_400_000, "WX2 162.400"], [162_475_000, "WX3 162.475"],
                          [162_425_000, "WX4 162.425"], [162_450_000, "WX5 162.450"], [162_500_000, "WX6 162.500"],
                          [162_525_000, "WX7 162.525"]]),
    "pager": dict(label="Pagers (POCSAG / FLEX)", kind="audio", rate=2_116_800, audio=22050, mode="NFM",
                  bw=16000, freq=929_612_500, tool="multimon-ng",
                  hint="Paging networks (US: 929–932 MHz, 152–159 MHz). Find active pager channels with a scan first.",
                  presets=[]),
    "aprs": dict(label="APRS packets", kind="audio", rate=2_116_800, audio=22050, mode="NFM", bw=16000,
                 freq=144_390_000, tool="multimon-ng",
                 hint="Amateur position/telemetry packets (1200 baud AFSK).",
                 presets=[[144_390_000, "North America 144.390"], [144_800_000, "Europe 144.800"],
                          [145_825_000, "ISS digipeater 145.825"]]),
    "sstv": dict(label="SSTV images", kind="audio", rate=2_048_000, audio=32000, mode="NFM", bw=16000,
                 freq=145_800_000, hint="Slow-scan TV pictures: ISS events on 145.800 FM, hams on 14.230 USB.",
                 presets=[[145_800_000, "ISS 145.800 FM"], [14_230_000, "20 m 14.230 USB"],
                          [21_340_000, "15 m 21.340 USB"], [28_680_000, "10 m 28.680 USB"]]),
    "ism": dict(label="Sensors & devices (rtl_433)", kind="iq", rate=250_000, freq=433_920_000, tool="rtl_433",
                hint="Weather stations, thermometers, tire-pressure sensors, doorbells, meters…",
                presets=[[433_920_000, "433.92 MHz"], [915_000_000, "915 MHz (US)"], [868_300_000, "868.3 MHz (EU)"],
                         [345_000_000, "345 MHz (alarm sensors)"], [315_000_000, "315 MHz (US cars/remotes)"]]),
    "mesh": dict(label="Meshtastic (LoRa)", kind="iq", rate=1_000_000, freq=906_875_000, tool="/usr/bin/python3",
                 hint="LoRa mesh messages on the public default channel (LongFast): text, positions, node names, telemetry.",
                 presets=[[906_875_000, "US LongFast 906.875"], [869_525_000, "EU LongFast 869.525"],
                          [916_000_000, "ANZ LongFast 916.000"]]),
    "dmr": dict(label="DMR digital voice", kind="audio", rate=1_920_000, audio=48000, mode="DISC", bw=12500,
                freq=446_000_000, tool="dsd-fme",
                hint="Talkgroup, radio IDs and color code of unencrypted DMR/P25/NXDN transmissions.",
                presets=[]),
}

# DMR key types -> (label, dsd-fme flag, input format hint)
DMR_KEYS = {
    "none": ("No key", None, ""),
    "aes": ("AES-128 / AES-256 (Motorola, Hytera)", "-H", "32 or 64 hex characters"),
    "bp": ("Basic Privacy (Motorola, 1–255)", "-b", "decimal key number"),
    "hytera_bp": ("Hytera Basic Privacy (10/32/64 hex)", "-H", "10, 32 or 64 hex characters"),
    "rc4": ("RC4 / DES (Motorola EP, P25, NXDN)", "-1", "hex, e.g. 10 characters for 40-bit RC4"),
    "tyt_bp": ("TYT 16-bit Basic Privacy", "-2", "4 hex characters"),
    "tyt_ap": ("TYT Advanced Privacy (PC4 128/256)", "-!", "32 or 64 hex characters"),
    "tyt_ep": ("TYT Enhanced Privacy (AES-128)", "-5", "32 hex characters"),
}

SAME_EVENTS = {
    "TOR": "Tornado Warning", "TOA": "Tornado Watch", "SVR": "Severe Thunderstorm Warning",
    "SVA": "Severe Thunderstorm Watch", "FFW": "Flash Flood Warning", "FFA": "Flash Flood Watch",
    "FLW": "Flood Warning", "FLA": "Flood Watch", "WSW": "Winter Storm Warning", "WSA": "Winter Storm Watch",
    "BZW": "Blizzard Warning", "HUW": "Hurricane Warning", "HUA": "Hurricane Watch", "TRW": "Tropical Storm Warning",
    "SMW": "Special Marine Warning", "SVS": "Severe Weather Statement", "SPS": "Special Weather Statement",
    "EWW": "Extreme Wind Warning", "FRW": "Fire Warning", "CEM": "Civil Emergency Message", "EVI": "Evacuation Immediate",
    "SPW": "Shelter in Place Warning", "AVW": "Avalanche Warning", "TSW": "Tsunami Warning", "TSA": "Tsunami Watch",
    "EQW": "Earthquake Warning", "HMW": "Hazardous Materials Warning", "LAE": "Local Area Emergency",
    "CAE": "Child Abduction Emergency", "ADR": "Administrative Message", "NPT": "National Periodic Test",
    "RMT": "Required Monthly Test", "RWT": "Required Weekly Test", "DMO": "Practice/Demo Warning",
    "EAN": "Emergency Action Notification", "NMN": "Network Message Notification",
}
SAME_ORG = {"WXR": "National Weather Service", "EAS": "EAS participant", "CIV": "Civil authorities",
            "PEP": "Primary Entry Point"}


def parse_same(msg):
    """ZCZC-ORG-EEE-PSSCCC-PSSCCC+TTTT-JJJHHMM-LLLLLLLL-"""
    m = re.match(r"ZCZC-(\w{3})-(\w{3})-([\d-]+)\+(\d{4})-(\d{7})-([^-]{1,8})-", msg)
    if not m:
        return None
    org, ev, areas, purge, issued, station = m.groups()
    fips = [a for a in areas.split("-") if a]
    day, hh, mm = int(issued[:3]), int(issued[3:5]), int(issued[5:7])
    return {"alert": SAME_EVENTS.get(ev, ev), "code": ev, "originator": SAME_ORG.get(org, org),
            "areas": fips, "duration": f"{int(purge[:2])}h{purge[2:]}m",
            "issued": f"day {day} {hh:02d}:{mm:02d} UTC", "station": station.strip()}


def parse_aprs_pos(info):
    m = re.search(r"(\d{2})(\d{2}\.\d+)([NS]).(\d{3})(\d{2}\.\d+)([EW])", info)
    if not m:
        return None
    lat = int(m[1]) + float(m[2]) / 60
    lon = int(m[4]) + float(m[5]) / 60
    return {"lat": round(-lat if m[3] == "S" else lat, 5), "lon": round(-lon if m[6] == "W" else lon, 5)}


class DataWorker(threading.Thread):
    def __init__(self, hub, cfg):
        super().__init__(daemon=True, name="data")
        self.hub, self.cfg = hub, cfg
        self.stop_evt = threading.Event()
        self.restart = False
        self.cmds = queue.Queue()
        self.events = deque(maxlen=300)
        self.nodes = load_nodes()  # meshtastic node table (persisted)
        self.error = None
        self.level = -200.0
        self.proc = None
        self.stats = {}
        self.audio_rate = 32000
        self._fds = []
        self._socks = []
        st = cfg.get("data")
        self.dec = st.get("dec", "rds")
        self.freqs = st.get("freqs", {})
        self.gain = st.get("gain")
        self.sstv_mode = st.get("sstv_mode", "NFM")
        self.mesh = {"region": "US", "preset": "LONG_FAST", "channel": "", "slot": 0, "freq": None, "channels": []}
        self.mesh.update(st.get("mesh") or {})
        self.dmr = {"cc": None, "key_type": "none", "key": ""}
        self.dmr.update(st.get("dmr") or {})
        self.started = time.time()

    # ---------------------------------------------------------------- api
    def stop(self):
        self.stop_evt.set()

    def command(self, msg):
        if msg.get("t") == "data_set":
            if msg.get("dec") in DECODERS:
                self.dec = msg["dec"]
            if msg.get("freq"):
                self.freqs[self.dec] = int(msg["freq"])
            if "gain" in msg:
                self.gain = msg["gain"]
            if msg.get("sstv_mode") in ("NFM", "USB", "LSB", "AM"):
                self.sstv_mode = msg["sstv_mode"]
            m = msg.get("mesh")
            if isinstance(m, dict):
                if m.get("region") in mesh.REGIONS:
                    self.mesh["region"] = m["region"]
                if m.get("preset") in mesh.PRESETS:
                    self.mesh["preset"] = m["preset"]
                if "channel" in m:
                    self.mesh["channel"] = str(m["channel"] or "")[:32]
                if "slot" in m:
                    self.mesh["slot"] = max(0, int(m["slot"] or 0))
                if "freq" in m:
                    self.mesh["freq"] = int(m["freq"]) if m["freq"] else None
            d = msg.get("dmr")
            if isinstance(d, dict):
                if "cc" in d:
                    self.dmr["cc"] = None if d["cc"] in (None, "", "any") else int(d["cc"])
                if d.get("key_type") in DMR_KEYS:
                    self.dmr["key_type"] = d["key_type"]
                if "key" in d:
                    self.dmr["key"] = re.sub(r"[^0-9A-Fa-f: ]", "", str(d["key"] or ""))[:160] \
                        if self.dmr["key_type"] != "bp" else re.sub(r"\D", "", str(d["key"] or ""))[:3]
            self._save()
            self.restart = True
        elif msg.get("t") == "mesh_key":
            a = msg.get("action")
            chans = [c for c in self.mesh["channels"] if c["name"] != msg.get("name")]
            if a == "add":
                name = str(msg.get("name") or "").strip()[:32]
                if not name:
                    raise ValueError("Channel name is required (it's part of how Meshtastic picks the key)")
                mesh.parse_key(msg.get("key"))  # validates, raises ValueError on a bad key
                chans.append({"name": name, "key": str(msg["key"]).strip()})
            self.mesh["channels"] = chans
            self._save()
            self._mesh_chans = self.mesh_channels()  # applies to the running decoder right away
            self.hub.send_json(self.snapshot())
        elif msg.get("t") == "data_clear":
            self.events.clear()
            self.hub.send_json({"t": "data_events", "list": []})
        elif msg.get("t") == "mesh_nodes_clear":
            self.nodes = {}
            save_nodes(self.nodes)
            self.hub.send_json({"t": "mesh_nodes", "list": []})

    def _save(self):
        self.cfg.update("data", {"dec": self.dec, "freqs": self.freqs, "gain": self.gain, "sstv_mode": self.sstv_mode,
                                 "mesh": self.mesh, "dmr": self.dmr})

    def mesh_params(self):
        m = self.mesh
        name, bw, sf, cr = mesh.PRESETS[m["preset"]]
        f, slot, n = mesh.slot_frequency(m["region"], m["preset"], m["channel"] or None, m["slot"])
        _, lo, hi = mesh.REGIONS[m["region"]]
        fits = bw / 1e6 <= (hi - lo) + 1e-9
        return {"name": name, "bw": bw, "sf": sf, "cr": cr, "slot_used": slot, "slots": n, "fits": fits,
                "freq": int(m["freq"] or f), "auto_freq": f, "rate": 2_000_000 if bw > 250_000 else 1_000_000}

    def mesh_channels(self):
        out = []
        for c in self.mesh["channels"]:
            try:
                out.append({"name": c["name"], "key": mesh.parse_key(c["key"])})
            except ValueError:
                pass
        return out

    def freq(self):
        if self.dec == "mesh":
            return self.mesh_params()["freq"]
        return int(self.freqs.get(self.dec) or DECODERS[self.dec]["freq"])

    def snapshot(self):
        spec = DECODERS[self.dec]
        return {"t": "data_status", "dec": self.dec, "freq": self.freq(), "gain": self.gain, "error": self.error,
                "level": round(self.level, 1), "running": self.proc is not None or spec["kind"] in ("mpx",) or
                self.dec == "sstv",
                "audio_rate": self.audio_rate if (spec["kind"] in ("audio", "mpx") or self.dec == "hd") else None,
                "sstv_mode": self.sstv_mode, "stats": self.stats, "uptime": round(time.time() - self.started),
                "mesh": {**{k: v for k, v in self.mesh.items() if k != "channels"}, **self.mesh_params(),
                         "channels": [{"name": c["name"], "key": self._mask(c["key"])} for c in self.mesh["channels"]],
                         "presets": {k: {"name": v[0], "bw": v[1], "sf": v[2], "cr": v[3]} for k, v in mesh.PRESETS.items()},
                         "regions": {k: v[0] for k, v in mesh.REGIONS.items()}},
                "dmr": {"cc": self.dmr["cc"], "key_type": self.dmr["key_type"], "key_set": bool(self.dmr["key"]),
                        "key_types": {k: [v[0], v[2]] for k, v in DMR_KEYS.items()}},
                "decoders": {k: {"label": v["label"], "hint": v["hint"], "presets": v["presets"], "freq": v["freq"],
                                 "kind": v["kind"], "available": self._available(k)} for k, v in DECODERS.items()}}

    def hello_extra(self):
        return [{"t": "data_events", "list": list(self.events)},
                {"t": "mesh_nodes", "list": list(self.nodes.values())}]

    @staticmethod
    def _mask(key):
        k = str(key)
        return (k[:4] + "…" + k[-2:]) if len(k) > 8 else "••••"

    @staticmethod
    def _available(k):
        tool = DECODERS[k].get("tool")
        if not tool:
            return True
        if k == "mesh":
            return shutil.which(tool) is not None and Path("/usr/lib/python3/dist-packages/gnuradio/lora_sdr").exists()
        return shutil.which(tool) is not None

    def emit(self, ev):
        ev = dict(ev, dec=ev.get("dec", self.dec), ts=time.time())
        if ev.get("event") != "progress":
            self.events.append({k: v for k, v in ev.items() if k != "png"})
        if "png" in ev:
            ev["png"] = "data:image/png;base64," + base64.b64encode(ev["png"]).decode()
        self.hub.send_json(dict(ev, t="data_event"))

    # ---------------------------------------------------------------- main
    def run(self):
        while not self.stop_evt.is_set():
            self.restart = False
            self.stats = {}
            self.started = time.time()
            sdr = None
            try:
                if not self._available(self.dec):
                    raise RtlSdrError(f"{DECODERS[self.dec]['label']}: decoder not installed in this image")
                sdr = RtlSdr(0)
                self.error = None
                self._run(sdr)
            except (RtlSdrError, OSError) as e:
                self.error = str(e)
                self.hub.send_json(self.snapshot())
                self.stop_evt.wait(3)
            finally:
                self._kill()
                if sdr:
                    sdr.close()

    def _kill(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin and p.stdin.close()
            except OSError:
                pass
            p.terminate()
            try:
                p.wait(4)
            except subprocess.TimeoutExpired:
                p.kill()

    def _run(self, sdr):
        spec = DECODERS[self.dec]
        f = self.freq()
        rate = self.mesh_params()["rate"] if self.dec == "mesh" else spec["rate"]
        kind = spec["kind"]
        sdr.set_sample_rate(rate)
        sdr.set_ppm(int(self.cfg.get("radio").get("ppm", 0)))
        sdr.set_gain(self.gain)
        hf = f < 28_800_000
        if hf and not getattr(sdr, "hf", False):
            sdr.set_direct_sampling(2)
        # audio decoders tune off-centre to keep the DC spike out of the channel; IQ tools expect centred signals
        offset = int(rate * 0.25) if kind in ("audio", "mpx") else 0
        sdr.set_center_freq(f - offset)
        spectrum = Spectrum(2048)
        demod = None
        sink = None
        tmp = Path(tempfile.mkdtemp(prefix="data-"))
        hdr = struct.Struct("<BdIfB")
        try:
            if kind in ("audio", "mpx"):
                mode = self.sstv_mode if self.dec == "sstv" else spec["mode"]
                demod = Demodulator(rate, mode, spec["bw"] if mode in ("NFM", "WFM", "DISC") else None,
                                    audio_rate=spec["audio"])
                self.audio_rate = demod.audio_rate
                sink = self._audio_sink(demod.audio_rate, tmp)
            else:
                sink = self._iq_sink(f, rate, tmp)
            self.hub.send_json(self.snapshot())
            last_status = 0
            while not self.stop_evt.is_set() and not self.restart:
                while not self.cmds.empty():
                    self.cmds.get_nowait()
                if kind == "iq":
                    raw = sdr.read_raw(CHUNK * 2)
                    iq = sdr.lut[np.frombuffer(raw, dtype=np.uint16)]
                else:
                    raw = None
                    iq = sdr.read(CHUNK)
                pwr = spectrum.process(iq)
                if demod is not None:
                    audio, self.level = demod.process(iq, offset)
                    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
                    sink(pcm, demod)
                    if self.dec != "dmr":  # DMR: the browser gets decoded voice from dsd-fme instead
                        self.hub.send_bytes(bytes([MSG_AUDIO]) + pcm.tobytes())
                else:
                    self.level = float(10 * np.log10(np.mean(np.abs(iq) ** 2) + 1e-12))
                    sink(raw, iq)
                if pwr is not None:
                    db = 10 * np.log10(pwr + 1e-15)
                    bins = np.clip((db + 127.5) * 2, 0, 255).astype(np.uint8)
                    self.hub.send_bytes(hdr.pack(MSG_FFT, float(f - offset), int(rate), float(self.level), 1)
                                        + bins.tobytes())
                now = time.time()
                if now - last_status > 1.0:
                    last_status = now
                    if self.proc is not None and self.proc.poll() is not None:
                        raise RtlSdrError(f"{spec['label']}: decoder exited ({self.proc.returncode}) "
                                          + (self.stats.get("last", "") or ""))
                    self.hub.send_json(self.snapshot())
        finally:
            for fd in self._fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds = []
            for s in self._socks:
                try:
                    s.close()
                except OSError:
                    pass
            self._socks = []
            self._kill()
            shutil.rmtree(tmp, ignore_errors=True)

    # ---------------------------------------------------------------- audio decoders
    def _audio_sink(self, arate, tmp):
        d = self.dec
        if d == "rds":
            dec = RdsDecoder(self._demod_rate_hint(), self._on_rds)
            return lambda pcm, demod: dec.process(demod.mpx) if demod.mpx is not None else None
        if d == "sstv":
            dec = SstvDecoder(arate, self.emit, self._save_image)
            return lambda pcm, demod: dec.process(pcm.astype(np.float32) / 32768)
        if d in ("same", "pager", "aprs"):
            mods = {"same": ["-a", "EAS"], "pager": ["-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400",
                                                    "-a", "FLEX"], "aprs": ["-a", "AFSK1200"]}[d]
            cmd = ["multimon-ng", "-q", "-t", "raw", "--timestamp"] + mods + ["-"]
            self._spawn(cmd, self._parse_multimon)
        elif d == "dmr":
            # dsd-fme reads 48 kHz s16 audio from a TCP server (SDR++ "network sink" style)
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            # decoded voice comes back over UDP (8 kHz s16 mono) and is streamed to the browser
            vsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            vsock.bind(("127.0.0.1", 0))
            vsock.settimeout(1.0)
            self._socks.append(vsock)
            cmd = ["dsd-fme", "-fa", "-i", f"tcp:127.0.0.1:{port}", "-o", f"udp:127.0.0.1:{vsock.getsockname()[1]}",
                   "-J", str(tmp / "events.log")]
            flag = DMR_KEYS[self.dmr["key_type"]][1]
            if flag and self.dmr["key"]:
                cmd += [flag, self.dmr["key"]]
            self._spawn(cmd, self._parse_dsd, stdin=False)
            self.audio_rate = 8000
            threading.Thread(target=self._dmr_voice, args=(vsock, self.proc), daemon=True).start()
            srv.settimeout(10)
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                raise RtlSdrError("DMR decoder did not connect: " + self.stats.get("last", "")) from None
            finally:
                srv.close()
            self._socks.append(conn)

            def w(pcm, demod):
                try:
                    conn.sendall(pcm.tobytes())
                except OSError:
                    pass
            return w
        return self._write_pcm

    def _dmr_voice(self, sock, proc):
        while proc.poll() is None and not self.stop_evt.is_set():
            try:
                buf = sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if buf:
                self.stats["voice"] = time.time()
                self.hub.send_bytes(bytes([MSG_AUDIO]) + buf[: len(buf) // 2 * 2])

    def _demod_rate_hint(self):
        spec = DECODERS[self.dec]
        d1 = max(1, int(round(spec["rate"] / 256000)))
        return spec["rate"] / d1

    def _write_pcm(self, pcm, demod):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.stdin.write(pcm.tobytes())
                p.stdin.flush()
            except (BrokenPipeError, OSError):
                pass

    def _spawn(self, cmd, parser, stdin=True):
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin else None, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=0)
        threading.Thread(target=self._reader, args=(self.proc, parser), daemon=True).start()

    def _reader(self, proc, parser):
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            self.stats["last"] = line[:200]
            try:
                parser(line)
            except Exception as e:  # a parser bug must never kill the reader
                self.stats["parse_error"] = str(e)

    # ---------------------------------------------------------------- parsers
    def _on_rds(self, ch):
        self.stats["rds_groups"] = ch.pop("groups", None)
        self.emit({"event": "rds", **ch})

    def _parse_multimon(self, line):
        # with --timestamp lines look like "2026-11-27 10:00:00: POCSAG1200: Address: ..."
        line = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d: ", "", line)
        if line.startswith("FLEX"):  # FLEX|time|baud/levels|cycle.frame|capcode|type|message
            parts = line.split("|")
            if len(parts) >= 6:
                self.emit({"event": "page", "proto": "FLEX", "address": parts[4].lstrip("0") or "0",
                           "type": parts[5].lower(), "text": "|".join(parts[6:]).strip()})
            return
        m = re.match(r"^(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d: )?([A-Z0-9]+): ?(.*)$", line)
        if not m:
            if self.stats.get("aprs_pending"):
                pend = self.stats.pop("aprs_pending")
                pend["info"] = line.strip()
                pos = parse_aprs_pos(line)
                if pos:
                    pend.update(pos)
                self.emit(pend)
            return
        kind, rest = m.groups()
        if kind == "EAS":
            if rest.startswith("ZCZC"):
                info = parse_same(rest) or {}
                self.emit({"event": "same", "raw": rest, **info})
            elif rest.startswith("NNNN"):
                self.emit({"event": "same_end", "raw": rest})
        elif kind.startswith("POCSAG"):
            pm = re.match(r"Address:\s*(\d+)\s+Function:\s*(\d)\s*(?:(Alpha|Numeric|Skyper):\s*(.*))?", rest)
            if pm:
                text = re.sub(r"<(NUL|ETX|EOT|ETB|LF|CR|DLE|SOH|STX)>", " ", pm[4] or "").strip()
                self.emit({"event": "page", "proto": kind, "address": pm[1], "function": pm[2],
                           "type": (pm[3] or "tone").lower(), "text": text})
        elif kind == "AFSK1200":
            am = re.match(r"fm (\S+) to (\S+)(?: via (\S+))?", rest)
            self.stats["aprs_pending"] = {"event": "aprs", "from": am[1] if am else "?", "to": am[2] if am else "",
                                          "path": am[3] if am and am[3] else "", "raw": rest}

    def _parse_dsd(self, line):
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)  # dsd-fme colours its terminal output
        low = line.lower()
        ev = {}
        for key, pat in (("tg", r"(?:TGT|TG|Talkgroup)[=: ]+(\d+)"), ("src", r"(?:SRC|Source)[=: ]+(\d+)"),
                         ("cc", r"(?:Color Code|CC)[=: ]+(\d+)"), ("slot", r"(?:Slot|TS)\s*([12])"),
                         ("nac", r"NAC[=: ]+([0-9A-Fa-f]+)"), ("ran", r"RAN[=: ]+(\d+)")):
            mm = re.search(pat, line)
            if mm:
                ev[key] = mm[1]
        if "sync" in low:
            sm = re.search(r"Sync:\s*([+-]?\S+)", line)
            if sm:
                self.stats["sync"] = sm[1]
        if ev.get("cc") is not None:
            self.stats["last_cc"] = ev["cc"]
        want = self.dmr.get("cc")
        cc_now = ev.get("cc", self.stats.get("last_cc"))
        if want is not None and cc_now is not None and int(cc_now) != want:
            self.stats["cc_filtered"] = self.stats.get("cc_filtered", 0) + 1
            return  # different colour code: another system sharing the frequency
        if ev or any(k in low for k in ("alias", "gps", "encrypt", "talker", "text message")):
            sig = (ev.get("tg"), ev.get("src"))
            if sig != self.stats.get("_last_sig") or any(k in low for k in ("alias", "gps", "text")):
                self.stats["_last_sig"] = sig
                self.emit({"event": "dmr", **ev, "text": line.strip()[:240]})

    # ---------------------------------------------------------------- IQ decoders
    def _iq_sink(self, f, rate, tmp):
        d = self.dec
        if d == "ism":
            cmd = ["rtl_433", "-r", "cu8:-", "-s", str(rate), "-f", str(f), "-F", "json", "-M", "level",
                   "-M", "time:iso"]
            self._spawn(cmd, self._parse_rtl433)
            return self._write_raw
        if d == "hd":
            fifo = tmp / "iq.fifo"
            os.mkfifo(fifo)
            aas = IMG_DIR / "hd"
            aas.mkdir(parents=True, exist_ok=True)
            self._hd_dir = aas
            afifo = tmp / "audio.wav"
            os.mkfifo(afifo)
            cmd = ["nrsc5", "-r", str(fifo), "--dump-aas-files", str(aas), "-o", str(afifo)]
            if f < 30_000_000:
                cmd.append("--am")
            cmd.append("0")  # with -r, nrsc5 takes only the program number
            self._spawn(cmd, self._parse_nrsc5, stdin=False)
            self.audio_rate = 44100
            threading.Thread(target=self._hd_audio, args=(afifo, self.proc), daemon=True).start()
            fd = None
            t_end = time.time() + 10
            while fd is None:  # wait for nrsc5 to open the FIFO (without blocking forever if it died)
                if self.proc.poll() is not None or time.time() > t_end:
                    raise RtlSdrError("HD Radio decoder failed to start: " + self.stats.get("last", ""))
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    time.sleep(0.1)
            os.set_blocking(fd, True)
            self._fds.append(fd)

            def w(raw, iq):
                try:
                    os.write(fd, raw)
                except OSError:
                    pass
            return w
        if d == "mesh":
            mp = self.mesh_params()
            cmd = ["/usr/bin/python3", str(Path(__file__).parent / "lora_rx.py"), "--rate", str(rate),
                   "--bw", str(mp["bw"]), "--sf", str(mp["sf"]), "--cr", str(mp["cr"] - 4), "--sync", "0x2B",
                   "--freq", str(f)]
            self._mesh_chans = self.mesh_channels()
            self._spawn(cmd, self._parse_lora)

            def w(raw, iq):
                p = self.proc
                if p and p.poll() is None:
                    try:
                        p.stdin.write(iq.astype(np.complex64).tobytes())
                    except (BrokenPipeError, OSError):
                        pass
            return w
        raise RtlSdrError("unknown decoder")

    def _hd_audio(self, path, proc):
        """nrsc5 decoded digital audio (WAV, 44.1 kHz stereo s16) -> browser (mono)."""
        try:
            with open(path, "rb") as f:  # blocks until nrsc5 opens it for writing
                f.read(44)  # WAV header
                while proc.poll() is None and not self.stop_evt.is_set():
                    buf = f.read(4 * 2048)
                    if not buf:
                        break
                    s = np.frombuffer(buf[: len(buf) // 4 * 4], dtype=np.int16).reshape(-1, 2)
                    mono = ((s[:, 0].astype(np.int32) + s[:, 1]) // 2).astype(np.int16)
                    self.hub.send_bytes(bytes([MSG_AUDIO]) + mono.tobytes())
        except OSError:
            pass

    def _write_raw(self, raw, iq):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.stdin.write(raw)
            except (BrokenPipeError, OSError):
                pass

    def _parse_rtl433(self, line):
        if not line.startswith("{"):
            return
        d = json.loads(line)
        d.pop("time", None)
        model = d.pop("model", "device")
        self.emit({"event": "sensor", "model": model, **{k: v for k, v in d.items() if not isinstance(v, (list, dict))}})

    _NRSC = [(re.compile(r"Station name: (.*)"), "station"), (re.compile(r"Slogan: (.*)"), "slogan"),
             (re.compile(r"Title: (.*)"), "title"), (re.compile(r"Artist: (.*)"), "artist"),
             (re.compile(r"Album: (.*)"), "album"), (re.compile(r"Genre: (.*)"), "genre"),
             (re.compile(r"Message: (.*)"), "message"), (re.compile(r"Alert: (.*)"), "alert"),
             (re.compile(r"Station location: (.*)"), "location"), (re.compile(r"Country: (.*)"), "country"),
             (re.compile(r"Audio program (\d+): (.*)"), "program"), (re.compile(r"MER: (.*)"), "mer"),
             (re.compile(r"BER: (.*)"), "ber"), (re.compile(r"Synchronized"), "sync"),
             (re.compile(r"Lost synchronization"), "lost")]

    def _parse_nrsc5(self, line):
        text = re.sub(r"^\d\d:\d\d:\d\d ", "", line)
        for rx, key in self._NRSC:
            m = rx.search(text)
            if not m:
                continue
            if key in ("mer", "ber"):
                self.stats[key] = m[1]
                return
            if key in ("sync", "lost"):
                self.stats["hd_sync"] = key == "sync"
                self.emit({"event": "hd", "status": "synchronized" if key == "sync" else "lost sync"})
                return
            val = m[2] if key == "program" else m[1]
            last = self.stats.setdefault("hd", {})
            if last.get(key) != val:
                last[key] = val
                self.emit({"event": "hd", key: val})
            return
        m = re.search(r"LOT file: .*name=([^,]+)", text)
        if m:
            name = m[1].strip()
            if name.lower().endswith((".jpg", ".jpeg", ".png", ".gif")):
                self.emit({"event": "hd", "image": f"/api/images/hd/{name}", "image_name": name})

    def _parse_lora(self, line):
        """gr-lora_sdr prints 'rx msg: 0x1, 0x2a, ...' then 'CRC valid!' / 'CRC invalid' per frame."""
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)  # strip colour codes
        if line.startswith("rx msg:"):
            try:
                self._lora_pending = bytes(int(t, 16) for t in line[7:].split(",") if t.strip())
            except ValueError:
                self._lora_pending = None
            return
        if "CRC" not in line or getattr(self, "_lora_pending", None) is None:
            return
        raw, self._lora_pending = self._lora_pending, None
        self.stats["lora_frames"] = self.stats.get("lora_frames", 0) + 1
        if "invalid" in line:
            self.stats["lora_crc_errors"] = self.stats.get("lora_crc_errors", 0) + 1
            return
        pkt = mesh.parse_packet(raw, getattr(self, "_mesh_chans", []))
        self.emit({"event": "mesh", **pkt})
        self._update_node(pkt)

    def _update_node(self, pkt):
        nid = pkt.get("from")
        if not nid:
            return
        n = self.nodes.setdefault(nid, {"id": nid, "packets": 0})
        n["packets"] += 1
        n["last"] = time.time()
        data = pkt.get("data") or {}
        if pkt.get("type") == "nodeinfo":
            n.update({k: data[k] for k in ("long_name", "short_name", "hw") if data.get(k)})
        elif pkt.get("type") == "position" and data.get("lat") is not None and data.get("lon") is not None \
                and not (data["lat"] == 0 and data["lon"] == 0):
            n.update(lat=data["lat"], lon=data["lon"], alt=data.get("alt"), pos_time=time.time())
            tr = n.setdefault("track", [])
            pt = [round(data["lat"], 6), round(data["lon"], 6), int(time.time())]
            if not tr or tr[-1][:2] != pt[:2]:
                tr.append(pt)
                del tr[:-100]
        elif pkt.get("type") == "telemetry":
            n.update({k: data[k] for k in ("battery", "voltage", "temp_c") if k in data})
        if pkt.get("hops") is not None:
            n["hops"] = pkt["hops"]
        if pkt.get("snr") is not None:
            n["snr"] = pkt["snr"]
        save_nodes(self.nodes)
        self.hub.send_json({"t": "mesh_nodes", "list": list(self.nodes.values())})

    # ---------------------------------------------------------------- images
    def _save_image(self, png, mode):
        IMG_DIR.mkdir(parents=True, exist_ok=True)
        name = f"sstv_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{mode.replace(' ', '')}.png"
        (IMG_DIR / name).write_bytes(png)
        return f"/api/images/{name}"
