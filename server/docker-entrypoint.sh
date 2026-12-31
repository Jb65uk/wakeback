#!/bin/sh
# Starts the WakeBack server in its container as an ordinary user instead of root.
#
# Earlier versions ran as root, so the data folder on the NAS (./data next to docker-compose.yml) belongs to
# root. Started as root (the default), this hands that folder to the server's own user (10001, "wakeback") and
# then gives up root for good before the server starts: nothing to do by hand after an update.
# If the folder can't be handed over (a network share that won't change owner), the server runs as root as it
# always did, and says so in the log. Started as another user already (`user:` in compose), it just runs.
set -e
DATA="${WAKEBACK_DATA_DIR:-/app/data}"
RUN_AS=10001
if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA"
    # only when something in there isn't the server's yet: the first start after the update, or a file copied in by hand
    if [ -n "$(find "$DATA" ! -user "$RUN_AS" -print -quit 2>/dev/null)" ]; then
        chown -R "$RUN_AS:$RUN_AS" "$DATA" 2>/dev/null || true
    fi
    if [ -z "$(find "$DATA" ! -user "$RUN_AS" -print -quit 2>/dev/null)" ] \
            && setpriv --reuid="$RUN_AS" --regid="$RUN_AS" --clear-groups test -w "$DATA" 2>/dev/null; then
        export HOME=/home/wakeback
        exec setpriv --reuid="$RUN_AS" --regid="$RUN_AS" --clear-groups --no-new-privs "$@"
    fi
    echo "WakeBack: couldn't hand $DATA to the server's own user, so it is running as root, as older versions did." >&2
fi
exec "$@"
