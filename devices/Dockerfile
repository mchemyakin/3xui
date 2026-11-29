# syntax=docker/dockerfile:1

FROM ubuntu:24.04 AS sota-package

ARG TARGETARCH=amd64
ARG SOTA_CONNECT_VERSION=1.8.11
ARG SOTA_CONNECT_DEB_URL=https://github.com/sotavpn/sotavpn-app/releases/download/v1.8.11/sotaconnect_amd64.deb
ARG SOTA_CONNECT_DEB_SHA256=383b8e5dee3efeead68c69e1cc27d90601299689f764e73fda5ea14afb9fa765
ARG UBUNTU_MIRROR=

COPY . /tmp/sota-device-context

RUN set -eux; \
    test "$TARGETARCH" = "amd64"; \
    if test -n "$UBUNTU_MIRROR"; then \
        sed -i "s|http://archive.ubuntu.com/ubuntu|$UBUNTU_MIRROR|g" /etc/apt/sources.list.d/ubuntu.sources; \
    fi; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        install -y --no-install-recommends ca-certificates curl; \
    if test -f /tmp/sota-device-context/sotaconnect_amd64.deb; then \
        cp /tmp/sota-device-context/sotaconnect_amd64.deb /tmp/sotaconnect_amd64.deb; \
    else \
        curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
            --connect-timeout 15 --max-time 180 \
            "$SOTA_CONNECT_DEB_URL" -o /tmp/sotaconnect_amd64.deb; \
    fi; \
    printf '%s  %s\n' "$SOTA_CONNECT_DEB_SHA256" /tmp/sotaconnect_amd64.deb | sha256sum -c -; \
    test "$(dpkg-deb -f /tmp/sotaconnect_amd64.deb Package)" = "sotavpn"; \
    test "$(dpkg-deb -f /tmp/sotaconnect_amd64.deb Version)" = "${SOTA_CONNECT_VERSION}+1892"; \
    test "$(dpkg-deb -f /tmp/sotaconnect_amd64.deb Architecture)" = "amd64"; \
    mkdir -p /opt/sota-root; \
    dpkg-deb --extract /tmp/sotaconnect_amd64.deb /opt/sota-root; \
    mkdir -p /opt/sota-root/usr/share/sota-device; \
    dpkg-deb -f /tmp/sotaconnect_amd64.deb Version > /opt/sota-root/usr/share/sota-device/version; \
    test -L /opt/sota-root/usr/bin/sotavpn; \
    test -x /opt/sota-root/usr/lib/sota-connect/sotavpn; \
    test -x /opt/sota-root/usr/libexec/sota-connect/kittend; \
    rm -f /tmp/sotaconnect_amd64.deb; \
    rm -rf /tmp/sota-device-context /var/lib/apt/lists/*

FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
ARG UBUNTU_MIRROR=

RUN set -eux; \
    if test -n "$UBUNTU_MIRROR"; then \
        sed -i "s|http://archive.ubuntu.com/ubuntu|$UBUNTU_MIRROR|g" /etc/apt/sources.list.d/ubuntu.sources; \
    fi; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        install -y --no-install-recommends \
        ca-certificates \
        dbus \
        gnome-keyring \
        libayatana-appindicator3-1 \
        libcurl4t64 \
        libglib2.0-0t64 \
        libgtk-3-0t64 \
        libsecret-1-0 \
        libstdc++6 \
        openbox \
        scrot \
        tesseract-ocr \
        tesseract-ocr-eng \
        tesseract-ocr-rus \
        tini \
        util-linux \
        xauth \
        xdotool \
        xvfb; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 10001 sota-connect; \
    useradd --uid 10001 --gid 10001 --home-dir /home/sota --create-home \
        --shell /usr/sbin/nologin sota

RUN set -eux; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update; \
    apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
        install -y --no-install-recommends libegl1 libgles2; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY --from=sota-package /opt/sota-root/ /
COPY entrypoint.sh /usr/local/bin/sota-device-entrypoint
COPY verify-image.sh /usr/local/bin/sota-device-verify

RUN set -eux; \
    chmod 0755 /usr/local/bin/sota-device-entrypoint /usr/local/bin/sota-device-verify; \
    mkdir -p /var/lib/sota-connect /home/sota; \
    chown -R 10001:10001 /home/sota /var/lib/sota-connect; \
    chmod 0700 /home/sota /var/lib/sota-connect; \
    : > /etc/machine-id; \
    if test -e /var/lib/dbus/machine-id; then : > /var/lib/dbus/machine-id; fi; \
    test ! -s /etc/machine-id; \
    test ! -s /var/lib/dbus/machine-id; \
    test ! -e /etc/systemd/system/multi-user.target.wants/sota-connect.service; \
    test -z "$(ls -A /var/lib/sota-connect)"; \
    test "$(cat /usr/share/sota-device/version)" = "1.8.11+1892"

LABEL org.opencontainers.image.title="Sota Connect offline device pilot" \
    org.opencontainers.image.version="1.8.11+1892" \
    org.opencontainers.image.source="https://github.com/sotavpn/sotavpn-app" \
    org.opencontainers.image.base.name="ubuntu:24.04"

ENV HOME=/home/sota \
    XDG_CONFIG_HOME=/home/sota/.config \
    XDG_DATA_HOME=/home/sota/.local/share \
    XDG_CACHE_HOME=/home/sota/.cache \
    DISPLAY=:99 \
    GDK_BACKEND=x11 \
    LIBGL_ALWAYS_SOFTWARE=1

USER 10001:10001
STOPSIGNAL SIGTERM
HEALTHCHECK NONE

ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/sota-device-entrypoint"]
