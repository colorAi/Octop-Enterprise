#!/bin/sh
set -eu
data_root="/var/lib/postgresql/data"
marker="${data_root}/enterprise-installation-id"
if [ "$(cat "${marker}" 2>/dev/null)" != "${OCTOP_INSTALLATION_ID:?}" ]; then
    echo "Installation mismatch. Use a fresh data directory or a matching complete backup." >&2
    exit 1
fi
if [ "$(id -u)" = "0" ]; then
    # Official postgres entrypoint chowns $PGDATA, not its 0700 bind-mounted parent.
    chown postgres:postgres "${data_root}"
    chmod 0700 "${data_root}"
fi
exec /usr/local/bin/docker-entrypoint.sh "$@"
