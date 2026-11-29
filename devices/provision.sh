#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

DEVICE_ID=${SOTA_DEVICE_ID:-group-4}
[[ "$DEVICE_ID" =~ ^group-[1-9][0-9]*$ ]] || {
    printf 'error=invalid_device_id\n' >&2
    exit 1
}
STATE_ROOT=${SOTA_DEVICE_STATE_ROOT:-/var/lib/sota-devices}
DEVICE_DIR="$STATE_ROOT/$DEVICE_ID"
CONTAINER_UID=${SOTA_DEVICE_UID:-10001}
CONTAINER_GID=${SOTA_DEVICE_GID:-10001}
temporary_id=
fallback_lock=

fail() {
    printf 'error=%s\n' "$1" >&2
    exit 1
}

cleanup() {
    if [[ -n "$temporary_id" && -f "$temporary_id" ]]; then
        rm -f -- "$temporary_id"
    fi
    if [[ -n "$fallback_lock" && -d "$fallback_lock" ]]; then
        rmdir -- "$fallback_lock" 2>/dev/null || true
    fi
}
trap cleanup EXIT

if [[ "$STATE_ROOT" == /var/lib/sota-devices && $EUID -ne 0 ]]; then
    fail root_required
fi
[[ "$CONTAINER_UID" =~ ^[0-9]+$ && "$CONTAINER_GID" =~ ^[0-9]+$ ]] || fail invalid_uid
[[ ! -L "$STATE_ROOT" ]] || fail unsafe_state_root

mkdir -p -- "$STATE_ROOT"
chmod 0700 "$STATE_ROOT"
[[ ! -L "$DEVICE_DIR" ]] || fail unsafe_device_state
mkdir -p -- "$DEVICE_DIR"
chmod 0700 "$DEVICE_DIR"

lock_path="$STATE_ROOT/.$DEVICE_ID.provision.lock"
if command -v flock >/dev/null 2>&1; then
    exec 9>"$lock_path"
    chmod 0600 "$lock_path"
    flock -n 9 || fail initialization_locked
else
    fallback_lock="$lock_path.d"
    mkdir -- "$fallback_lock" 2>/dev/null || fail initialization_locked
fi

home_dir="$DEVICE_DIR/home"
sota_state_dir="$DEVICE_DIR/sota-connect"
backup_dir="$DEVICE_DIR/backups"
machine_id="$DEVICE_DIR/machine-id"

mkdir -p -- "$home_dir" "$sota_state_dir" "$backup_dir" \
    "$home_dir/.config" "$home_dir/.local" "$home_dir/.local/share" \
    "$home_dir/.local/share/keyrings" "$home_dir/.cache"
chmod 0700 "$home_dir" "$sota_state_dir" "$backup_dir" \
    "$home_dir/.config" "$home_dir/.local" "$home_dir/.local/share" \
    "$home_dir/.local/share/keyrings" "$home_dir/.cache"

if [[ -L "$machine_id" || ( -e "$machine_id" && ! -f "$machine_id" ) ]]; then
    fail unsafe_machine_id
fi

if [[ -f "$machine_id" ]]; then
    [[ -s "$machine_id" ]] || fail empty_machine_id
else
    command -v systemd-id128 >/dev/null 2>&1 || fail machine_id_generator_missing
    temporary_id=$(mktemp "$DEVICE_DIR/.identity.new.XXXXXX")
    chmod 0600 "$temporary_id"
    if ! systemd-id128 new >"$temporary_id" 2>/dev/null; then
        fail machine_id_initialization_failed
    fi
    [[ -s "$temporary_id" ]] || fail machine_id_initialization_failed
    if ! ln -- "$temporary_id" "$machine_id" 2>/dev/null; then
        [[ -f "$machine_id" && ! -L "$machine_id" ]] || fail machine_id_commit_failed
    fi
    [[ -s "$machine_id" ]] || fail machine_id_commit_failed
    rm -f -- "$temporary_id"
    temporary_id=
fi

chmod 0600 "$machine_id"
chmod 0700 "$STATE_ROOT" "$DEVICE_DIR" "$home_dir" "$sota_state_dir" "$backup_dir"

if [[ $EUID -eq 0 ]]; then
    chown 0:0 "$STATE_ROOT" "$DEVICE_DIR" "$backup_dir"
    chown "$CONTAINER_UID:$CONTAINER_GID" \
        "$home_dir" "$home_dir/.config" "$home_dir/.local" \
        "$home_dir/.local/share" "$home_dir/.local/share/keyrings" \
        "$home_dir/.cache" "$sota_state_dir" "$machine_id"
fi

printf 'device=%s\nstate=ready\nmachine_id=present\n' "$DEVICE_ID"
