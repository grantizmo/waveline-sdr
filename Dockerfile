# ---------- build stage: rtl-sdr-blog driver, readsb, nrsc5 (HD Radio), dsd-fme (DMR)
FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git pkg-config ca-certificates autoconf automake libtool \
        libusb-1.0-0-dev libncurses-dev zlib1g-dev libzstd-dev \
        libao-dev libfftw3-dev \
        libsndfile1-dev libpulse-dev libcodec2-dev libitpp-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/rtlsdrblog/rtl-sdr-blog /src/rtl-sdr \
    && cmake -S /src/rtl-sdr -B /src/rtl-sdr/build -DCMAKE_BUILD_TYPE=Release \
        -DINSTALL_UDEV_RULES=OFF -DDETACH_KERNEL_DRIVER=ON \
    && cmake --build /src/rtl-sdr/build -j"$(nproc)" \
    && cmake --install /src/rtl-sdr/build \
    && DESTDIR=/out cmake --install /src/rtl-sdr/build \
    && ldconfig

RUN git clone --depth 1 https://github.com/wiedehopf/readsb /src/readsb \
    && make -C /src/readsb -j"$(nproc)" RTLSDR=yes \
    && install -D -m755 /src/readsb/readsb /out/usr/local/bin/readsb

# HD Radio (NRSC-5) receiver: station info, song metadata, album art, digital audio
RUN git clone --depth 1 https://github.com/theori-io/nrsc5 /src/nrsc5 \
    && cmake -S /src/nrsc5 -B /src/nrsc5/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /src/nrsc5/build -j"$(nproc)" \
    && DESTDIR=/out cmake --install /src/nrsc5/build

# DMR / P25 / NXDN decoder (dsd-fme) with its mbelib vocoder fork
RUN git clone --depth 1 -b ambe_tones https://github.com/lwvmobile/mbelib /src/mbelib \
    && cmake -S /src/mbelib -B /src/mbelib/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /src/mbelib/build -j"$(nproc)" \
    && cmake --install /src/mbelib/build && DESTDIR=/out cmake --install /src/mbelib/build && ldconfig
RUN git clone --depth 1 https://github.com/lwvmobile/dsd-fme /src/dsd-fme \
    && cmake -S /src/dsd-fme -B /src/dsd-fme/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /src/dsd-fme/build -j"$(nproc)" \
    && DESTDIR=/out cmake --install /src/dsd-fme/build

# ---------- build stage: gr-lora_sdr (LoRa receiver used for Meshtastic)
FROM debian:bookworm-slim AS lora
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git pkg-config ca-certificates \
        gnuradio-dev pybind11-dev python3-dev python3-numpy libspdlog-dev libgmp-dev \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/tapparelj/gr-lora_sdr /src/gr-lora_sdr \
    && cmake -S /src/gr-lora_sdr -B /src/gr-lora_sdr/build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr \
    && cmake --build /src/gr-lora_sdr/build -j"$(nproc)" \
    && DESTDIR=/out cmake --install /src/gr-lora_sdr/build

# ---------- Leaflet (map library), bundled so maps work with no internet
FROM python:3.11-slim-bookworm AS web
ARG LEAFLET=1.9.4
RUN python -c "import io, urllib.request, zipfile; \
z = zipfile.ZipFile(io.BytesIO(urllib.request.urlopen('https://github.com/Leaflet/Leaflet/releases/download/v${LEAFLET}/leaflet.zip', timeout=60).read())); \
[z.extract(n, '/tmp/l') for n in z.namelist() if n in ('dist/leaflet.js', 'dist/leaflet.css') or n.startswith('dist/images/')]" \
    && mv /tmp/l/dist /leaflet && ls -R /leaflet && test -s /leaflet/leaflet.js

# ---------- runtime
FROM python:3.11-slim-bookworm
# gnss-sdr: GPS receiver · multimon-ng: pagers/APRS/NOAA SAME · rtl-433: ISM sensors
# python3-gnuradio (Debian's python3) runs the LoRa flowgraph for Meshtastic
RUN apt-get update && apt-get install -y --no-install-recommends \
        libusb-1.0-0 libncurses6 zlib1g libzstd1 gnss-sdr multimon-ng rtl-433 \
        libao4 libfftw3-single3 libsndfile1 libpulse0 libcodec2-1.0 libitpp8v5 \
        python3 python3-numpy python3-packaging \
        libgnuradio-runtime3.10.5 libgnuradio-pmt3.10.5 libgnuradio-blocks3.10.5 libgnuradio-filter3.10.5 \
        libgnuradio-fft3.10.5 libgnuradio-analog3.10.5 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/usr/local/ /usr/local/
# GNU Radio python bindings only (the Debian 'gnuradio' package would pull in a whole Qt/GTK desktop)
COPY --from=lora /usr/lib/python3/dist-packages/gnuradio /usr/lib/python3/dist-packages/gnuradio
COPY --from=lora /usr/lib/python3/dist-packages/pmt /usr/lib/python3/dist-packages/pmt
COPY --from=lora /out/usr/ /usr/
# gr-lora_sdr installs into python3.11/site-packages; Debian's gnuradio package lives in python3/dist-packages
RUN mv /usr/lib/python3.11/site-packages/gnuradio/lora_sdr /usr/lib/python3/dist-packages/gnuradio/ \
    && rm -rf /usr/lib/python3.11/site-packages/gnuradio \
    && /usr/bin/python3 -c "from gnuradio import gr, blocks, lora_sdr; print('gr-lora_sdr OK', gr.version())"
# gnss-sdr/rtl-433 pull in Debian's older librtlsdr; make sure everything uses the rtl-sdr-blog build (V4 support)
ENV LD_LIBRARY_PATH=/usr/local/lib
RUN ldconfig
# Pick the fastest SIMD kernels for this CPU (build on the Pi itself so NEON is profiled there)
RUN volk_gnsssdr_profile > /dev/null 2>&1 || true

COPY app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY --from=web /leaflet /app/static/vendor/leaflet
COPY app /app
WORKDIR /app
ENV DATA_DIR=/data PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1
VOLUME /data
# 8443 = the app over HTTPS, 8080 = redirect to HTTPS (or the app itself with TLS=0)
EXPOSE 8080 8443
CMD ["python", "run.py"]
