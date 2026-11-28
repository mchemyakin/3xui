#!/bin/bash
set -euo pipefail

RELEASE_REPO=${SOTA_RELEASE_REPO:-mchemyakin/sota-export-web-installer}
RELEASE_VERSION=${SOTA_RELEASE_VERSION:-v1.0.0}

prepare_source() {
    local source=$1
    source=$(realpath "$source")
    if [[ $source != /opt/sota-export-web ]]; then
        mkdir -p /opt/sota-export-web
        tar --exclude=.git --exclude=.venv --exclude=.data --exclude=.pytest_cache --exclude=__pycache__ -C "$source" -cf - . | tar -C /opt/sota-export-web -xf -
        chmod 755 /opt/sota-export-web
    fi
    bash /opt/sota-export-web/deploy/install_public.sh "$@"
}

if [[ $EUID -ne 0 ]]; then
    echo "Run the installer as root: bash install.sh" >&2
    exit 1
fi
if [[ -n ${SOTA_SOURCE_DIR:-} ]]; then
    printf '[Sota Export] Using local source: %s\n' "$SOTA_SOURCE_DIR"
    prepare_source "$SOTA_SOURCE_DIR" "$@"
    exit 0
fi

if ! command -v wget >/dev/null || ! command -v tar >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq wget tar
fi

asset="sota-export-web-$RELEASE_VERSION.tar.gz"
download_base="https://github.com/$RELEASE_REPO/releases/download/$RELEASE_VERSION"
workdir=$(mktemp -d /tmp/sota-export-install.XXXXXX)
trap 'rm -rf "$workdir"' EXIT

printf '\n[Sota Export] Downloading %s, release %s...\n' "$RELEASE_REPO" "$RELEASE_VERSION"
wget -q --show-progress -O "$workdir/$asset" "$download_base/$asset"
wget -q -O "$workdir/$asset.sha256" "$download_base/$asset.sha256"
(
    cd "$workdir"
    sha256sum -c "$asset.sha256"
)
mkdir -p "$workdir/source"
tar -xzf "$workdir/$asset" --strip-components=1 -C "$workdir/source"
if [[ ! -f $workdir/source/deploy/install_public.sh ]]; then
    echo "The release archive has an invalid structure." >&2
    exit 1
fi

printf '[Sota Export] Archive verified. Starting installation...\n'
prepare_source "$workdir/source" "$@"
