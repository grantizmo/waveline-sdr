# Waveline SDR

A minimal, browser-based RTL-SDR console that runs in Docker on a Raspberry Pi 4B.

- **Radio**: live spectrum and waterfall. Demodulates WFM, NFM, AM, USB, LSB and CW and streams the audio to your browser. Click to tune, scroll to zoom, drag to pan.
- **Scanner**: scans a frequency range or your bookmarks. Every channel inside the current 0.8 × sample-rate window is checked from the FFT at the same time, so it only retunes when the range is wider than that. It stops on activity, holds until the signal has been gone for the hang time, then moves on. It can record each hit automatically.
- **Channels (find & surf)**: **Scan all frequencies** sweeps 0.5 MHz–1.766 GHz (HF needs an RTL-SDR Blog V4 or direct sampling). It finds every signal above the noise and stores it in a list. Band presets check fixed channel plans: FM, AM broadcast (MW), airband, NOAA weather, marine VHF, MURS, FRS, GMRS (with repeater inputs), PMR446, CB, 2 m, 70 cm, and ISM 433/915. *Keep watching* repeats the sweep to catch intermittent users such as FRS/GMRS walkie-talkies. Surf the list with ‹ › or `[` / `]`, click to tune, ★ to bookmark, or *Scan list* to stop on whichever channel goes active. Clock spurs and bare carriers are filtered out of open sweeps.
- **Scan page**: a full-page view of a sweep. It shows progress (%, window n/N, elapsed, time remaining, windows/s, signals found, new, rejected) and an overview of the whole range with every hit marked. You also get the live spectrum of the current window against its threshold line, a sortable results table (click a row to listen), and a verbose log with one line per window (noise floor, timing, hits, rejected spurs) plus one line per signal. Results can be **saved as named lists**: Load or Merge a list into the channel list, Scan it for activity, export it as CSV/JSON, or delete it.
- **Data page (decoders)**: one decoder at a time takes the dongle:
  - **FM RDS**: station name, RadioText, call sign, program type, clock.
  - **HD Radio** (nrsc5): station, artist/title, album art, digital audio. Only works on HD stations.
  - **NOAA weather alerts** (SAME headers via multimon-ng).
  - **Pagers** (POCSAG/FLEX) and **APRS**.
  - **SSTV** live pictures: Martin, Scottie, Robot, PD; saved to `./data/images`.
  - **ISM sensors** (rtl_433, about 200 device types).
  - **Meshtastic** (LoRa via gr-lora_sdr): the default public channel is decrypted, private channels show as encrypted.
  - **DMR / P25 / NXDN** metadata (dsd-fme).

  Scans also label digital TV channels ("ATSC TV · RF n"). ATSC video itself is 6 MHz wide, beyond an RTL-SDR, so it can be identified but not watched.
- **Auto scan**: keeps cycling a band preset (GMRS, FRS, MURS, NOAA, marine…), a saved list, bookmarks or a custom range, and catches anything that transmits. You set the **switching interval** (time per tuning step, 64 ms–10 s), the hang time, the sensitivity, and an optional max hold (skips stations that never stop transmitting). Each hit is logged with time, length and peak level. It can be recorded as audio and/or **I/Q**, and **identified** automatically.
- **I/Q captures & signal checker** (Recordings › I/Q captures): the raw ~256 kHz channel is kept (`./data/iq`, oldest pruned past `IQ_MAX_GB`, default 4). **Identify** reports what a capture is: LoRa/Meshtastic (with preset), DMR (sync type and color code), P25, NXDN, POCSAG/FLEX, APRS, SAME, NFM voice (with CTCSS tone), AM/SSB, FM broadcast (stereo/RDS), carrier or noise, plus its measurements. **Decode** runs any decoder on the capture later, with keys entered at decode time (Meshtastic base64, DMR AES/BP/RC4…). An **AES-256 key generator** gives each key in base64 and hex. 500 kHz LoRa (ShortTurbo/LongTurbo) is wider than the captures and can only be decoded live.
- **Recordings**: WAV files (32 kHz mono) saved to `./data/recordings`. You can play, download or delete them in the UI.
- **ADS-B**: hands the dongle to [readsb](https://github.com/wiedehopf/readsb) and shows aircraft on a **map** (heading, altitude colour, trails, range rings around your receiver) or a radar plot, with a table. Click a row to find the aircraft on the map.
- **Meshtastic map** (Data › Meshtastic › Map): every node that broadcasts its position, with its recent track, battery, hops and when it was last heard. Nodes are kept in `./data/mesh_nodes.json` across restarts; *Forget nodes* clears them.
- **Offline maps** (Settings): every map tile you view is cached in `./data/tiles`. To prepare for no internet, frame an area on the map, choose a zoom range and download it; *Offline only* stops the box from going online for tiles. Tiles come from [OpenTopoMap](https://opentopomap.org) (a volunteer service, so downloads are limited to 6,000 tiles per area and rate-limited), or from your own tile server (Custom, `https://…/{z}/{x}/{y}.png`). The map library is bundled in the image. tile.openstreetmap.org isn't offered because its usage policy doesn't allow apps to proxy and cache its tiles.
- **Bigger view of decoded data**: ⤢ on the Data page's *Decoded* list enlarges it to full screen, the same for every decoder (APRS, DMR, pagers, ISM, Meshtastic…), with a filter box. Tap any item (here or in a recording's results) to open it with every field, the picture, and a map for positions. ⤢ on the *Now* card makes it full screen too.
- **Export**: every list has an *Export* button that saves it as **TXT** (aligned columns), **CSV** (opens in Excel) or **PDF** (printable table): scan results, saved lists, the Radio channel list, bookmarks, auto scan hits, decoded data, Meshtastic nodes, ADS-B aircraft, recordings and a recording's decode results. Files are made in the browser; a filter that is set applies to the export.
- **GPS**: a real position fix from [GNSS-SDR](https://gnss-sdr.org), a full software GPS receiver. The app streams 1575.42 MHz samples into it through a FIFO, then shows tracked satellites with C/N0, a sky plot, lat/lon/altitude/HDOP, and a button to use the fix as the ADS-B receiver location. It needs an **active GPS antenna with sky view**, powered with the bias-tee; time to first fix is usually 1–3 minutes. *Quick sky check* is a lightweight acquisition-only mode for aiming the antenna. On the Pi the receiver defaults to 1.2 MS/s with 6 channels to fit the CPU. Set `GPS_RATE=2048000` / `GPS_CHANNELS=8` if the GPS tab doesn't warn about falling behind.

The dongle can only serve one mode at a time. Clicking the Radio, ADS-B or GPS tab switches which one owns it. A dot on the tab shows the current owner.

## Raspberry Pi 4B setup

```bash
# 1. Keep the kernel DVB-T driver away from the dongle (one-time, then reboot)
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf
sudo reboot

# 2. Build and run (the first build compiles librtlsdr + readsb, ~10 min on a Pi 4)
docker compose up -d --build

# 3. Open https://<pi-address>:8443  (http://<pi-address>:8080 redirects there)
```

64-bit Raspberry Pi OS (arm64) is recommended. Memory use is about 150–250 MB.

## Login and HTTPS

- The whole app (pages, API, live stream) is behind one login. The first start creates **admin / admin**; a banner stays up until you change it in **Settings › Account**. Changing the password signs out every other browser. The account lives in `./data/auth.json`; delete that file to reset to admin / admin.
- The app serves **HTTPS on 8443**; port 8080 only redirects to it. The first start makes a self-signed certificate (`./data/certs`), so browsers warn once. To use your own, open **Settings › HTTPS certificate** and choose or paste the certificate (PEM; server certificate first, then any intermediates) and its unencrypted private key. It's checked (the key must match the certificate) and applies to new connections right away, no restart. *Use self-signed* goes back to a fresh self-signed certificate.
- Behind your own HTTPS reverse proxy, set `TLS=0` to serve plain HTTP on 8080. If you publish 8443 on a different port, set `HTTPS_PUBLIC_PORT` so the redirect points to it.
- HTTPS also lets phones use "Use this device's location" for the receiver position.

## Phones

The layout adapts to phone screens: the tabs scroll sideways, side panels move under the main view, controls get bigger touch targets, and tap-to-tune / drag-to-pan work on the waterfall (+/− buttons zoom). Add the page to your home screen for a full-screen app.

## Network dongle (rtl_tcp)

Set `RTL_TCP=host:port` (for example in a `.env` file next to `docker-compose.yml`) and the app uses an `rtl_tcp` server instead of a local USB dongle. Radio, scanner, GPS and ADS-B all work this way; for ADS-B, the app streams the samples into readsb itself.

### Testing on Windows with rtl_tcp

1. Install the WinUSB driver for the dongle with [Zadig](https://zadig.akeo.ie): Options → List All Devices → pick **Bulk-In, Interface (Interface 0)** → WinUSB → Replace Driver.
2. Get `rtl_tcp.exe` from the [rtl-sdr-blog Windows release](https://github.com/rtlsdrblog/rtl-sdr-blog/releases) and run `rtl_tcp -a 0.0.0.0`.
3. `docker compose -f docker-compose.yml -f docker-compose.rtltcp.yml up -d --build`. The override drops USB passthrough, which Docker Desktop doesn't have, and points the app at `host.docker.internal:1234`.

## Testing on Windows with usbipd (alternative)

Docker containers can't see Windows USB devices directly. Use [usbipd-win](https://github.com/dorssel/usbipd-win) to attach the dongle to WSL:

```powershell
winget install usbipd            # once
usbipd list                      # find the BUSID of "Bulk-In, Interface" 0bda:2838
usbipd bind --busid <BUSID>      # once, from an *admin* PowerShell
usbipd attach --wsl --busid <BUSID>
docker compose up -d --build
```

Then open https://localhost:8443. You have to run `usbipd attach` again after you replug the dongle or reboot.

## Configuration

Everything is set from the UI and saved to `./data/config.json`. The UI covers gain, PPM, sample rate, FFT size, bias-tee, HF direct sampling, bookmarks, scanner settings and the receiver location used for ADS-B range. `START_MODE` in `docker-compose.yml` picks the mode used at boot.

## Layout

```
app/rtlsdr.py   ctypes binding to librtlsdr (rtl-sdr-blog build: V3/V4 + generic dongles)
app/dsp.py      decimators, mixer, FM/AM/SSB demodulators, spectrum
app/radio.py    radio worker: waterfall, audio, squelch, scanner, recorder
app/adsb.py     readsb supervisor and aircraft.json relay
app/bands.py    band presets (channel plans) for the channel finder
app/gps.py      GPS: GNSS-SDR supervisor (position fix) + quick FFT acquisition
app/gnss-sdr.conf  GNSS-SDR receiver configuration template
app/server.py   FastAPI: one WebSocket for control and streams, REST for recordings
app/static/     the UI (plain HTML/CSS/JS, no build step)
```
