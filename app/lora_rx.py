#!/usr/bin/python3
"""LoRa receiver (gr-lora_sdr) for Meshtastic. Runs under Debian's python3 with GNU Radio.

stdin : complex64 I/Q at --rate, centred on the LoRa channel
stdout: gr-lora_sdr's own frame printout, one frame = two lines:
          rx msg: 0x1, 0x2a, ...      (payload bytes, hex)
          CRC valid! | CRC invalid
        (No Python blocks in the flowgraph: they crash Debian's GNU Radio build; the app parses this text.)
"""
import argparse

from gnuradio import blocks, gr
from gnuradio import lora_sdr as L


def sync_symbols(sync, sf):
    """Sync word -> the two modulated sync symbols, as real Semtech radios send them.

    Each nibble is a signed 4-bit value x 8, modulo 2^SF. gr-lora_sdr's own conversion treats the nibbles as
    unsigned, which only agrees for nibbles < 8 or at SF7 - e.g. Meshtastic's 0x2B sends 16 and -40 (=2008 at SF11),
    not 16 and 88, so gr-lora_sdr alone never finds Meshtastic packets above SF7.
    """
    def s(nib):
        return ((nib - 16 if nib >= 8 else nib) * 8) % (1 << sf)
    return [s((sync >> 4) & 0xF), s(sync & 0xF)]


class LoraRx(gr.top_block):
    def __init__(self, rate, bw, sf, sync, cr=1, freq=906875000, soft=True, throttle=False, preamble=16):
        gr.top_block.__init__(self, "lora_rx")
        os_factor = int(round(rate / bw))
        src = blocks.file_descriptor_source(gr.sizeof_gr_complex, 0, False)
        # SF11+ at 4x oversampling needs more than GNU Radio's default buffer or frame_sync silently stalls
        src.set_min_output_buffer(1 << 20)
        if throttle:  # file tests: frame_sync needs (near) real-time pacing for its header feedback
            thr = blocks.throttle(gr.sizeof_gr_complex, rate * 2)
            thr.set_min_output_buffer(1 << 20)
            self.connect(src, thr)
            src = thr
        # Meshtastic transmits a 16-symbol preamble; frame_sync must be told, or it looks for the sync word too early
        fsync = L.frame_sync(int(freq), int(bw), sf, False, sync_symbols(sync, sf), os_factor, preamble)
        demod = L.fft_demod(soft, True)
        gray = L.gray_mapping(soft)
        deint = L.deinterleaver(soft)
        ham = L.hamming_dec(soft)
        debug = __import__("os").environ.get("LORA_DEBUG") == "1"
        hdr = L.header_decoder(False, cr, 255, True, 2, debug)
        dew = L.dewhitening()
        crc = L.crc_verif(2, True)  # 2 = print payload as hex
        self.msg_connect((hdr, "frame_info"), (fsync, "frame_info"))
        self.connect(src, fsync, demod, gray, deint, ham, hdr, dew, crc)
        self.connect((crc, 0), blocks.null_sink(gr.sizeof_char))
        self.connect((crc, 1), blocks.null_sink(gr.sizeof_char))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=1e6)
    ap.add_argument("--bw", type=float, default=250000)
    ap.add_argument("--sf", type=int, default=11)
    ap.add_argument("--sync", type=lambda s: int(s, 0), default=0x2B)
    ap.add_argument("--cr", type=int, default=1, help="coding rate 1..4 = 4/5..4/8")
    ap.add_argument("--freq", type=float, default=906.875e6)
    ap.add_argument("--throttle", action="store_true")
    ap.add_argument("--preamble", type=int, default=16, help="preamble length in symbols (Meshtastic: 16)")
    a = ap.parse_args()
    tb = LoraRx(a.rate, a.bw, a.sf, a.sync, cr=a.cr, freq=a.freq, throttle=a.throttle, preamble=a.preamble)
    tb.start()
    tb.wait()


if __name__ == "__main__":
    main()
