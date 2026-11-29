"""Meshtastic over-the-air packet decoding (LoRa payload -> header -> AES-CTR -> protobuf).

Only channels using the public default key (e.g. the stock "LongFast" primary channel) can be read;
anything on a private key is shown as encrypted.
"""
import base64
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DEFAULT_KEY = base64.b64decode("1PG7OiApB1nwvP+rz05pAQ==")
BROADCAST = 0xFFFFFFFF

PORTS = {1: "text", 3: "position", 4: "nodeinfo", 5: "routing", 6: "admin", 7: "text (compressed)",
         8: "waypoint", 32: "reply", 34: "paxcounter", 65: "store & forward", 66: "range test",
         67: "telemetry", 70: "traceroute", 71: "neighbor info", 73: "map report"}

HW = {0: "unset", 4: "T-Beam", 9: "RAK4631", 10: "Heltec V2.1", 11: "T-Beam S3", 25: "Station G1",
      31: "T-Echo", 39: "Heltec V3", 43: "Heltec Wireless Tracker", 44: "Heltec Wireless Paper",
      47: "RP2040 LoRa", 48: "T-Deck", 50: "Heltec HT62", 64: "Heltec Mesh Node T114", 71: "Seeed Tracker T1000-E",
      255: "private hw"}


# Modem presets: (display/channel name, bandwidth Hz, spreading factor, coding rate denominator 5..8)
PRESETS = {
    "LONG_TURBO": ("LongTurbo", 500_000, 11, 8),
    "LONG_FAST": ("LongFast", 250_000, 11, 5),
    "LONG_MODERATE": ("LongMod", 125_000, 11, 8),
    "LONG_SLOW": ("LongSlow", 125_000, 12, 8),
    "VERY_LONG_SLOW": ("VLongSlow", 62_500, 12, 8),
    "MEDIUM_SLOW": ("MediumSlow", 250_000, 10, 5),
    "MEDIUM_FAST": ("MediumFast", 250_000, 9, 5),
    "SHORT_SLOW": ("ShortSlow", 250_000, 8, 5),
    "SHORT_FAST": ("ShortFast", 250_000, 7, 5),
    "SHORT_TURBO": ("ShortTurbo", 500_000, 7, 5),
}

# Regions: (label, start MHz, end MHz) - from the Meshtastic firmware region table (sub-GHz ones an RTL-SDR can hear)
REGIONS = {
    "US": ("United States", 902.0, 928.0), "EU_868": ("Europe 868", 869.4, 869.65),
    "EU_433": ("Europe 433", 433.0, 434.0), "ANZ": ("Australia / NZ", 915.0, 928.0),
    "ANZ_433": ("Australia / NZ 433", 433.05, 434.79), "CN": ("China", 470.0, 510.0),
    "JP": ("Japan", 920.5, 923.5), "KR": ("Korea", 920.0, 923.0), "TW": ("Taiwan", 920.0, 925.0),
    "RU": ("Russia", 868.7, 869.2), "IN": ("India", 865.0, 867.0), "NZ_865": ("New Zealand 865", 864.0, 868.0),
    "TH": ("Thailand", 920.0, 925.0), "UA_433": ("Ukraine 433", 433.0, 434.7), "UA_868": ("Ukraine 868", 868.0, 868.6),
    "MY_433": ("Malaysia 433", 433.0, 435.0), "MY_919": ("Malaysia 919", 919.0, 924.0),
    "SG_923": ("Singapore", 917.0, 925.0), "PH_433": ("Philippines 433", 433.0, 434.7),
    "PH_868": ("Philippines 868", 868.0, 869.4), "PH_915": ("Philippines 915", 915.0, 918.0),
    "KZ_433": ("Kazakhstan 433", 433.075, 434.775), "KZ_863": ("Kazakhstan 863", 863.0, 868.0),
    "NP_865": ("Nepal", 865.0, 868.0), "BR_902": ("Brazil", 902.0, 907.5),
}


def djb2(s):
    h = 5381
    for c in s.encode():
        h = (h * 33 + c) & 0xFFFFFFFF
    return h


def slot_frequency(region, preset, channel_name=None, slot=0):
    """Firmware formula: slot = djb2(channel name) % numChannels (unless a slot number is set)."""
    _, lo, hi = REGIONS[region]
    name, bw, _, _ = PRESETS[preset]
    bw_mhz = bw / 1e6
    n = max(1, int((hi - lo) / bw_mhz))
    ch = (int(slot) - 1) if slot else djb2(channel_name or name) % n
    return round((lo + bw_mhz / 2 + ch * bw_mhz) * 1e6), ch + 1, n


def parse_key(text):
    """Meshtastic PSK as shown in the app/CLI: base64 (16 or 32 bytes), '0x..' hex, or the 1-byte shorthand."""
    t = (text or "").strip()
    if not t:
        return None
    if t.lower().startswith("0x"):
        raw = bytes.fromhex(t[2:])
    else:
        try:
            raw = base64.b64decode(t + "=" * (-len(t) % 4), validate=True)
        except ValueError:
            raw = bytes.fromhex(t)
    if len(raw) == 1:  # shorthand: 1 = default key, 2..10 = default key with last byte bumped, 0 = no crypto
        if raw[0] == 0:
            return b""
        return DEFAULT_KEY[:-1] + bytes([(DEFAULT_KEY[-1] + raw[0] - 1) & 0xFF])
    if len(raw) not in (16, 32):
        raise ValueError("Key must be 16 bytes (AES-128) or 32 bytes (AES-256)")
    return raw


def channel_hash(name, key):
    h = 0
    for b in name.encode():
        h ^= b
    for b in key:
        h ^= b
    return h


DEFAULT_CHANNELS = {channel_hash(p[0], DEFAULT_KEY): p[0] for p in PRESETS.values()}


# ------------------------------------------------------------------ tiny protobuf reader
def _varint(b, i):
    v = s = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << s
        if not c & 0x80:
            return v, i
        s += 7
        if s > 63:
            raise ValueError("varint too long")


def pb(b):
    """protobuf bytes -> {field: [values]} (varint ints, fixed as raw bytes, len-delimited as bytes)."""
    out, i = {}, 0
    while i < len(b):
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if f == 0:
            raise ValueError("bad field")
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v, i = b[i:i + 8], i + 8
        elif wt == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        elif wt == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError("bad wire type")
        if i > len(b):
            raise ValueError("truncated")
        out.setdefault(f, []).append(v)
    return out


def _one(d, f, default=None):
    v = d.get(f)
    return v[0] if v else default


def _f32(raw):
    return struct.unpack("<f", raw)[0] if isinstance(raw, (bytes, bytearray)) and len(raw) == 4 else None


def _s32(raw):
    return struct.unpack("<i", raw)[0] if isinstance(raw, (bytes, bytearray)) and len(raw) == 4 else None


def _zz(v):  # int32 sent as varint (two's complement 64-bit)
    return v - (1 << 64) if v and v >= 1 << 63 else v


def _str(v):
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else None


def node_id(n):
    return f"!{n:08x}"


# ------------------------------------------------------------------ packet
def decrypt(header, ciphertext, key=DEFAULT_KEY):
    pid, sender = header["id"], header["from"]
    nonce = struct.pack("<QII", pid, sender, 0)
    c = Cipher(algorithms.AES(key), modes.CTR(nonce)).decryptor()
    return c.update(ciphertext) + c.finalize()


def parse_payload(port, p):
    """Decode a Data.payload for the common apps. Returns a dict of readable fields."""
    try:
        if port in (1,):
            return {"text": p.decode("utf-8", "replace")}
        d = pb(p)
        if port == 3:
            lat, lon = _s32(_one(d, 1)), _s32(_one(d, 2))
            out = {}
            if lat is not None and lon is not None:
                out.update(lat=lat / 1e7, lon=lon / 1e7)
            if 3 in d:
                out["alt"] = _zz(_one(d, 3))
            if 4 in d:
                out["time"] = struct.unpack("<I", _one(d, 4))[0] if len(_one(d, 4)) == 4 else None
            return out
        if port == 4:
            return {"id": _str(_one(d, 1)), "long_name": _str(_one(d, 2)), "short_name": _str(_one(d, 3)),
                    "hw": HW.get(_one(d, 5, 0), f"hw {_one(d, 5, 0)}")}
        if port == 67:
            out = {}
            if 2 in d:
                m = pb(_one(d, 2))
                out.update(battery=_one(m, 1), voltage=_f32(_one(m, 2)), ch_util=_f32(_one(m, 3)),
                           air_util=_f32(_one(m, 4)), uptime=_one(m, 5))
            if 3 in d:
                m = pb(_one(d, 3))
                out.update(temp_c=_f32(_one(m, 1)), humidity=_f32(_one(m, 2)), pressure_hpa=_f32(_one(m, 3)))
            return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items() if v is not None}
        if port == 71:
            return {"neighbors": len(d.get(4, []))}
        if port == 70:
            return {"route": [node_id(struct.unpack("<I", x)[0]) for x in d.get(1, []) if len(x) == 4]}
    except (ValueError, IndexError, struct.error):
        pass
    return {"bytes": len(p)}


def _try_decode(hdr_ids, body, key):
    plain = body if key == b"" else decrypt(hdr_ids, body, key)
    d = pb(plain)
    port = _one(d, 1)
    payload = _one(d, 2, b"")
    if port is None or port not in PORTS or not isinstance(payload, (bytes, bytearray)):
        raise ValueError("not a Data message")
    return port, payload


def parse_packet(raw, channels=()):
    """raw LoRa payload -> dict (header + decoded content if readable).

    channels: [{"name": str, "key": bytes}] user channels; the public default channel is always tried too.
    Channels whose name+key hash matches the packet's channel byte are tried first.
    """
    if len(raw) < 16:
        return {"error": f"short packet ({len(raw)} bytes)"}
    dest, sender, pid = struct.unpack_from("<III", raw, 0)
    flags, chan = raw[12], raw[13]
    hdr = {"to": "broadcast" if dest == BROADCAST else node_id(dest), "from": node_id(sender), "id": pid,
           "hop_limit": flags & 7, "hop_start": flags >> 5, "want_ack": bool(flags & 8),
           "via_mqtt": bool(flags & 16), "channel_hash": chan, "channel": DEFAULT_CHANNELS.get(chan)}
    hdr["hops"] = max(0, hdr["hop_start"] - hdr["hop_limit"]) if hdr["hop_start"] else None
    cands = list(channels) + [{"name": DEFAULT_CHANNELS.get(chan, "default"), "key": DEFAULT_KEY}]
    cands.sort(key=lambda c: 0 if c.get("key") is not None and channel_hash(c["name"], c["key"]) == chan else 1)
    ids = {"id": pid, "from": sender}
    for c in cands:
        if c.get("key") is None:
            continue
        try:
            port, payload = _try_decode(ids, raw[16:], c["key"])
        except (ValueError, IndexError):
            continue
        hdr["channel"] = c["name"]
        hdr["key"] = "default" if c["key"] == DEFAULT_KEY else ("none" if c["key"] == b"" else
                                                                 f"AES-{len(c['key']) * 8}")
        hdr["type"] = PORTS[port]
        hdr["data"] = parse_payload(port, payload)
        return hdr
    hdr["encrypted"] = True
    hdr["type"] = "encrypted"
    return hdr
