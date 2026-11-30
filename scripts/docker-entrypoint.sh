#!/bin/sh
# Container entrypoint: the data folders may be volumes or a platform's persistent disk (Render mounts one owned by
# root), so start as root, hand the writable folders to the unprivileged `app` user, then run the command as it.
set -e
if [ "$(id -u)" = "0" ]; then
    for dir in /app/logs /data "$SERVICES_DATA_DIR" "$LIBRARY_DATA_DIR" "$LOG_DIR" "$(dirname "${DATABASE_PATH:-/data/app.db}")"; do
        [ -n "$dir" ] && mkdir -p "$dir" && chown -R app "$dir"
    done
    # A home `app` can read: libpq looks for an optional client certificate in ~/.postgresql/ and treats a
    # permission error there (HOME would still be /root) as fatal, so Postgres connections would all fail.
    export HOME=/home/app
    mkdir -p "$HOME" && chown app "$HOME"
    exec setpriv --reuid=app --regid=app --clear-groups "$@"
fi
# Started as a non-root user (Hugging Face Spaces runs the image as uid 1000 = `app`): no folders to hand over, but
# libpq still needs a HOME it can read (see above), and the platform may leave HOME at / or unset.
[ -w "${HOME:-/nonexistent}" ] || export HOME=/home/app
exec "$@"
