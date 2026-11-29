"""Band presets for the survey (channel finder). Frequencies in Hz.

kind "grid": a fixed list of channels; each one is measured from the FFT.
kind "open": a free sweep; signals are found as peaks above the noise floor.
"""

HF_MIN = 500_000  # RTL-SDR Blog V4 tunes HF natively; other dongles need direct sampling
VHF_MIN = 24_000_000
MAX = 1_766_000_000


def grid(start, stop, step, mode, bw, name=None, first=1):
    out, i, f = [], 0, start
    while f <= stop + 1:
        out.append({"freq": int(round(f)), "mode": mode, "bw": int(bw), "name": name.format(first + i) if name else ""})
        i += 1
        f = start + i * step
    return out


def listed(freqs_mhz, mode, bw, name):
    return [{"freq": int(round(f * 1e6)), "mode": mode, "bw": int(bw), "name": name.format(i + 1)}
            for i, f in enumerate(freqs_mhz)]


def _frs():
    ch = [462.5625 + 0.025 * i for i in range(7)] + [467.5625 + 0.025 * i for i in range(7)] + \
         [462.550 + 0.025 * i for i in range(8)]
    return listed(ch, "NFM", 12500, "FRS {}")


def _gmrs():
    ch = [462.5625 + 0.025 * i for i in range(7)] + [467.5625 + 0.025 * i for i in range(7)] + \
         [462.550 + 0.025 * i for i in range(8)]
    out = listed(ch, "NFM", 12500, "GMRS {}")
    out += [{"freq": int(round((467.550 + 0.025 * i) * 1e6)), "mode": "NFM", "bw": 12500,
             "name": f"GMRS {15 + i}R input"} for i in range(8)]
    return out


_CB = [26.965, 26.975, 26.985, 27.005, 27.015, 27.025, 27.035, 27.055, 27.065, 27.075, 27.085, 27.105,
       27.115, 27.125, 27.135, 27.155, 27.165, 27.175, 27.185, 27.205, 27.215, 27.225, 27.255, 27.235,
       27.245, 27.265, 27.275, 27.285, 27.295, 27.305, 27.315, 27.325, 27.335, 27.345, 27.355, 27.365,
       27.375, 27.385, 27.395, 27.405]

_NOAA = [("WX1", 162.550), ("WX2", 162.400), ("WX3", 162.475), ("WX4", 162.425), ("WX5", 162.450),
         ("WX6", 162.500), ("WX7", 162.525)]

_MURS = [{"freq": 151_820_000, "mode": "NFM", "bw": 11250, "name": "MURS 1"},
         {"freq": 151_880_000, "mode": "NFM", "bw": 11250, "name": "MURS 2"},
         {"freq": 151_940_000, "mode": "NFM", "bw": 11250, "name": "MURS 3"},
         {"freq": 154_570_000, "mode": "NFM", "bw": 16000, "name": "MURS 4 (Blue Dot)"},
         {"freq": 154_600_000, "mode": "NFM", "bw": 16000, "name": "MURS 5 (Green Dot)"}]


def _marine():
    out = grid(156_000_000, 157_425_000, 25000, "NFM", 12500)
    names = {156_800_000: "Ch 16 distress", 156_450_000: "Ch 9 calling", 157_100_000: "Ch 22A USCG",
             156_650_000: "Ch 13 bridge", 156_300_000: "Ch 6 safety"}
    for c in out:
        c["name"] = names.get(c["freq"], "")
    return out


PRESETS = {
    "all":    {"label": "Everything", "kind": "open", "start": VHF_MIN, "stop": MAX, "hf_start": HF_MIN},
    "fm":     {"label": "FM broadcast", "kind": "grid", "channels": lambda: grid(87_500_000, 108_000_000, 100_000, "WFM", 180_000)},
    "mw":     {"label": "AM broadcast (MW)", "kind": "grid", "hf": True, "channels": lambda: grid(530_000, 1_700_000, 10_000, "AM", 10_000)},
    "air":    {"label": "Airband", "kind": "grid", "channels": lambda: grid(118_000_000, 136_975_000, 25_000, "AM", 8000)},
    "noaa":   {"label": "NOAA weather", "kind": "grid", "channels": lambda: [
        {"freq": int(f * 1e6), "mode": "NFM", "bw": 12500, "name": n} for n, f in _NOAA]},
    "marine": {"label": "Marine VHF", "kind": "grid", "channels": _marine},
    "murs":   {"label": "MURS", "kind": "grid", "channels": lambda: [dict(c) for c in _MURS]},
    "frs":    {"label": "FRS", "kind": "grid", "channels": _frs},
    "gmrs":   {"label": "GMRS (+ repeater inputs)", "kind": "grid", "channels": _gmrs},
    "pmr446": {"label": "PMR446 (EU)", "kind": "grid", "channels": lambda: grid(446_006_250, 446_193_750, 12_500, "NFM", 12500, "PMR {}")},
    "cb":     {"label": "CB 27 MHz", "kind": "grid", "hf": True, "channels": lambda: listed(_CB, "AM", 8000, "CB {}")},
    "2m":     {"label": "2 m amateur", "kind": "grid", "channels": lambda: grid(144_000_000, 148_000_000, 12_500, "NFM", 12500)},
    "70cm":   {"label": "70 cm amateur", "kind": "grid", "channels": lambda: grid(420_000_000, 450_000_000, 12_500, "NFM", 12500)},
    "ism433": {"label": "ISM 433 MHz", "kind": "open", "start": 433_050_000, "stop": 434_790_000},
    "ism915": {"label": "ISM 902–928 MHz", "kind": "open", "start": 902_000_000, "stop": 928_000_000},
}


def preset_list():
    return [{"id": k, "label": v["label"], "kind": v["kind"], "hf": bool(v.get("hf"))} for k, v in PRESETS.items()]


def us_tv_channel(freq):
    """US broadcast TV (ATSC, 6 MHz channels): returns (rf_channel, lower_edge_hz) or None."""
    if 54e6 <= freq < 72e6:
        ch = 2 + int((freq - 54e6) // 6e6)
        return ch, 54e6 + (ch - 2) * 6e6
    if 76e6 <= freq < 88e6:
        ch = 5 + int((freq - 76e6) // 6e6)
        return ch, 76e6 + (ch - 5) * 6e6
    if 174e6 <= freq < 216e6:
        ch = 7 + int((freq - 174e6) // 6e6)
        return ch, 174e6 + (ch - 7) * 6e6
    if 470e6 <= freq < 608e6:
        ch = 14 + int((freq - 470e6) // 6e6)
        return ch, 470e6 + (ch - 14) * 6e6
    return None


ATSC_PILOT = 309_441  # Hz above the channel's lower edge


def guess_mode(freq, bw):
    """Pick a demodulator and channel width for a signal found by an open sweep."""
    if freq < 1_800_000:
        return "AM", 10000, 10000
    if freq < 30_000_000:
        return "AM", 8000, 5000
    if 87_500_000 <= freq <= 108_000_000:
        return "WFM", 180000, 100000
    if 108_000_000 <= freq < 137_000_000:
        return "AM", 8000, 25000
    if bw > 60000:
        return "WFM", 180000, 0
    if bw > 18000:
        return "NFM", 25000, 0
    return "NFM", 12500, 0


def snap(freq, step):
    if step:
        return int(round(freq / step) * step)
    for s in (12500, 6250, 5000):
        g = round(freq / s) * s
        if abs(g - freq) <= 1200:
            return int(g)
    return int(round(freq / 1000) * 1000)
