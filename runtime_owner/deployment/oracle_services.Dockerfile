# Build only the allowlisted services context emitted by the Oracle bundler.
FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS native
COPY debian-bookworm.sources /tmp/debian-bookworm.sources
RUN apt-get -o Dir::Etc::sourcelist=/tmp/debian-bookworm.sources -o Dir::Etc::sourceparts=- \
        -o Acquire::Retries=0 update \
    && apt-get -o Dir::Etc::sourcelist=/tmp/debian-bookworm.sources -o Dir::Etc::sourceparts=- \
        -o Acquire::Retries=0 install -y --no-install-recommends build-essential gpgv pkg-config xz-utils
COPY build_native_runtime.sh download_native_sources.py zlib-1.4-signature.json /tmp/
RUN sh /tmp/build_native_runtime.sh

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70 AS builder
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app HOME=/tmp
# Carry the pinned Debian libraries and their real dpkg records.
# zlib is built from pinned source and copied from the native stage.
COPY debian-bookworm.sources /tmp/debian-bookworm.sources
RUN apt-get -o Dir::Etc::sourcelist=/tmp/debian-bookworm.sources -o Dir::Etc::sourceparts=- \
        -o Acquire::Retries=0 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update \
    && apt-get -o Dir::Etc::sourcelist=/tmp/debian-bookworm.sources -o Dir::Etc::sourceparts=- \
        -o Acquire::Retries=0 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 install -y --no-install-recommends \
        libc6=2.36-9+deb12u15 libbz2-1.0=1.0.8-5+b1 libdb5.3=5.3.28+dfsg2-1 libffi8=3.4.4-1 \
        libgdbm6=1.23-3 libgdbm-compat4=1.23-3 libgomp1=12.2.0-14+deb12u1 \
        liblzma5=5.4.1-1+deb12u2 libreadline8=8.2-1.3 libssl3=3.0.22-1~deb12u2 \
        libzstd1=1.5.4+dfsg2-5+deb12u1 zlib1g \
        ca-certificates=20250419~deb12u2 tzdata=2026f-0+deb12u1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.services.lock requirements.build.lock /app/
RUN python -m pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: -r requirements.build.lock \
    && python -m pip install --no-cache-dir --no-deps --require-hashes -r requirements.services.lock \
    && python -m pip check \
    && groupadd --gid 987 binana \
    && useradd --uid 999 --gid 987 --no-create-home --shell /usr/sbin/nologin binana
COPY services /app/services
COPY runtime_stable_panel.py durable_outbox.py owner_monitor.py validate_support.py oracle_panel.py /app/
COPY controllers /app/controllers
COPY RELEASE_MODE RELEASE_SHA256.txt LICENSE /app/
RUN chmod 0444 /app/RELEASE_MODE /app/RELEASE_SHA256.txt
COPY stage_runtime.py /tmp/stage_runtime.py
RUN python /tmp/stage_runtime.py && python -m pip uninstall -y pip

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:9dac0a79194e45a7da0158a9c6da57b217585af0786db3845d1f0ec1a0dd182f
ENV PATH=/usr/local/bin LD_LIBRARY_PATH=/usr/local/lib \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app HOME=/tmp
COPY --from=builder /usr/local /usr/local
COPY --from=builder /runtime-extra/ /
COPY --from=native /opt/native/lib/ /usr/local/lib/
COPY --from=native /opt/native/share/binana-native-runtime.json /usr/local/share/binana-native-runtime.json
COPY --from=native /tmp/native-source/ncurses-6.6/COPYING /usr/local/share/licenses/ncurses-6.6.txt
COPY --from=native /tmp/native-source/util-linux-2.42.4/libuuid/COPYING /usr/local/share/licenses/libuuid-2.42.4.txt
COPY --from=native /tmp/native-source/zlib-1.4/LICENSE /usr/local/share/licenses/zlib-1.4.txt
COPY --from=builder /etc/passwd /etc/group /etc/
COPY --from=builder /app /app
COPY validate_runtime_security.py /usr/local/share/validate_runtime_security.py
WORKDIR /app
USER 999:987
# Building/running this image without a service command cannot start a bot.
CMD ["python", "-c", "print('BINANA support image: choose an explicit service in compose.json')"]
