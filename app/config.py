import copy
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

log = logging.getLogger("config")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
REC_DIR = DATA_DIR / "recordings"
CONFIG_FILE = DATA_DIR / "config.json"
BACKUP_FILE = DATA_DIR / "config.json.bak"

DEFAULTS = {
    "radio": {
        "center": 100_000_000,
        "freq": 100_000_000,
        "mode": "WFM",
        "bw": 180000,
        "gain": None,  # None = auto
        "ppm": 0,
        "rate": 2_048_000,
        "fft": 2048,
        "squelch": -120.0,
        "biast": False,
        "direct": 0,
        "rec_iq": True,   # Rec button also captures I/Q for later analysis/decoding
    },
    "scanner": {
        "start": 144_000_000,
        "stop": 146_000_000,
        "step": 12500,
        "mode": "NFM",
        "bw": 12500,
        "hang": 2.0,
        "autorecord": False,
    },
    "bookmarks": [
        {"name": "FM broadcast", "freq": 100_000_000, "mode": "WFM", "bw": 180000},
        {"name": "Airband (example)", "freq": 121_500_000, "mode": "AM", "bw": 8000},
        {"name": "NOAA WX (US)", "freq": 162_550_000, "mode": "NFM", "bw": 12500},
        {"name": "Marine Ch16", "freq": 156_800_000, "mode": "NFM", "bw": 12500},
    ],
    "autoscan": {"source": "preset", "preset": "gmrs", "interval_ms": 250, "max_hold": 0, "rec_audio": True,
                 "rec_iq": True, "identify": True, "snr": 10, "hang": 3},
    "channels": [],  # survey results (channel surfing list)
    "lists": [],     # saved scan lists: [{name, created, note, items: [...]}]
    "station": {"lat": None, "lon": None},
    "data": {"dec": "rds", "freqs": {}, "gain": None, "sstv_mode": "NFM"},
    "adsb": {"gain": None},
    "maps": {"source": "topo", "custom_url": "", "offline": False},
    "gps": {"biast": False, "gain": 49.6, "engine": "fix"},  # engine: fix (GNSS-SDR) | acq (quick sky check)
}


class Config:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = copy.deepcopy(DEFAULTS)
        try:
            REC_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if CONFIG_FILE.exists():
            saved = self._read(CONFIG_FILE)
            if saved is None:
                # Never silently replace a config we couldn't read: keep it aside, fall back to the last backup
                bad = CONFIG_FILE.with_name(f"config.json.bad-{time.strftime('%Y%m%d-%H%M%S')}")
                try:
                    CONFIG_FILE.replace(bad)
                    log.error("config.json could not be parsed; kept as %s", bad.name)
                except OSError:
                    pass
                saved = self._read(BACKUP_FILE)
            for k, v in (saved or {}).items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k].update(v)
                else:
                    self.data[k] = v

    @staticmethod
    def _read(path):
        try:
            # utf-8-sig: tolerate a byte-order mark (e.g. a file saved by Windows tools)
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def get(self, section):
        with self.lock:
            return copy.deepcopy(self.data[section])

    def update(self, section, values):
        with self.lock:
            if isinstance(self.data.get(section), dict) and isinstance(values, dict):
                self.data[section].update(values)
            else:
                self.data[section] = values
            tmp = CONFIG_FILE.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
                if CONFIG_FILE.exists() and self._read(CONFIG_FILE) is not None:
                    shutil.copy2(CONFIG_FILE, BACKUP_FILE)  # keep the previous good version
                tmp.replace(CONFIG_FILE)
            except OSError:
                pass
