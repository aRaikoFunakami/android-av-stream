# 概要: LGPL v2.1 以降の構成の FFmpeg と、それに合わせた PyAV をビルドし、サービスのイメージを作る。
#   docker build .                 … 配布用
#   docker build --target test .   … 同じ FFmpeg でテストを動かす
FROM python:3.13-slim-trixie AS ffmpeg
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends ca-certificates curl g++ gcc gnupg make nasm pkg-config xz-utils >/dev/null
WORKDIR /src
ARG FFMPEG=9.1
ARG FFMPEG_SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
RUN curl -sSfLO https://ffmpeg.org/releases/ffmpeg-$FFMPEG.tar.xz \
 && echo "$FFMPEG_SHA256  ffmpeg-$FFMPEG.tar.xz" | sha256sum -c - \
 && tar xf ffmpeg-$FFMPEG.tar.xz --one-top-level=ffmpeg --strip-components=1
# 使う機能だけを有効にする（rtsp の demuxer は、テストが中継から受けるのに使う）。--enable-gpl / --enable-version3 / --enable-nonfree は付けない（ライセンスが変わる）
RUN cd ffmpeg && ./configure --prefix=/opt/ffmpeg --enable-shared --disable-static --disable-programs --disable-doc --disable-debug \
      --disable-autodetect --disable-everything --enable-network \
      --enable-protocol=tcp,udp,rtp --enable-muxer=rtsp,rtp --enable-demuxer=h264,rtsp --enable-parser=h264 --enable-decoder=h264 --enable-encoder=mjpeg > /src/configure.txt \
 && grep -qx "License: LGPL version 2.1 or later" /src/configure.txt \
 && { make -j"$(nproc | awk '{print ($1 > 3) ? 3 : $1}')" >/dev/null 2>/src/make.err || { tail -20 /src/make.err; exit 1; }; } \
 && make install >/dev/null && mkdir -p /opt/ffmpeg/licenses && cp COPYING.LGPLv2.1 LICENSE.md /src/configure.txt /opt/ffmpeg/licenses/

FROM ffmpeg AS deps
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
ENV PKG_CONFIG_PATH=/opt/ffmpeg/lib/pkgconfig LD_LIBRARY_PATH=/opt/ffmpeg/lib UV_PROJECT_ENVIRONMENT=/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync -q --frozen --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync -q --frozen --no-dev --no-editable

FROM deps AS test
COPY --from=bluenviron/mediamtx:1.23.0 /mediamtx /bin/mediamtx
RUN uv sync -q --frozen
COPY tests ./tests
RUN uv run --frozen ruff check . && uv run --frozen pytest -q -n 4

FROM python:3.13-slim-trixie
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends adb >/dev/null && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:8588238c9a5a00aa542906b6ec7e6d5541d9ffb9b5d0f6e1bc0e365e2303079e --chmod=644 \
  https://github.com/Genymobile/scrcpy/releases/download/v3.3.4/scrcpy-server-v3.3.4 /app/scrcpy-server.jar
COPY --from=ffmpeg /opt/ffmpeg/lib/ /opt/ffmpeg/lib/
COPY --from=ffmpeg /opt/ffmpeg/licenses/ /licenses/ffmpeg/
COPY THIRD_PARTY_LICENSES.md /licenses/
COPY --from=deps /venv /venv
ENV PATH=/venv/bin:$PATH LD_LIBRARY_PATH=/opt/ffmpeg/lib PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/docs', timeout=3)"
CMD ["uvicorn", "android_av_stream.app:app", "--host", "0.0.0.0", "--port", "8000"]
