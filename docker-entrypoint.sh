#!/bin/sh
# Settle which database this container uses, hand a SQLite volume over to the unprivileged
# user, then get out of the way.
#
# This script is the only thing that runs as root, it runs as root only long enough to do
# that, and then it `exec`s — so the server, not this shell, is PID 1 and receives SIGTERM
# directly from Fly (or from `docker stop`).
#
#   LOOM_DATABASE_URL            PostgreSQL. Nothing on this container's disk is touched.
#   LOOM_DB                      SQLite, in the file at this absolute path.
#   LOOM_DB_BACKEND              optional: `postgresql` or `sqlite`, to say it outright.
#
# Anything that does not name exactly one database stops here with EX_CONFIG. The image has
# no default to fall back on: a server that starts on a database nobody chose looks like a
# clean boot, and its entries die with the container. docs/DATABASE.md is the operator's
# side of this.
#
# A refusal names the SETTING, never its value: LOOM_DATABASE_URL holds a password, and
# LOOM_DB does too on the day somebody puts the URL in the wrong variable.
set -eu

refuse() {
    printf 'docker-entrypoint: %s\n' "$@" >&2
    exit 78   # EX_CONFIG
}

# A blank value is a setting that went wrong, typically a template whose variable was never
# filled in. Read as "not set", it would select the other database.
for name in LOOM_DB_BACKEND LOOM_DATABASE_URL LOOM_DB; do
    eval "present=\${$name+yes} value=\${$name-}"
    if [ -n "$present" ] && [ -z "$(printf %s "$value" | tr -d '[:space:]')" ]; then
        refuse "$name is set but blank: give it a value or remove it"
    fi
done
unset value

case "${LOOM_DB_BACKEND-}" in
    postgresql)
        [ -z "${LOOM_DB+yes}" ] ||
            refuse "LOOM_DB_BACKEND is postgresql, but LOOM_DB names a SQLite file: remove one"
        [ -n "${LOOM_DATABASE_URL+yes}" ] ||
            refuse "LOOM_DB_BACKEND is postgresql, but LOOM_DATABASE_URL is not set"
        backend=postgresql ;;
    sqlite)
        [ -z "${LOOM_DATABASE_URL+yes}" ] ||
            refuse "LOOM_DB_BACKEND is sqlite, but LOOM_DATABASE_URL is set too: remove one"
        [ -n "${LOOM_DB+yes}" ] ||
            refuse "LOOM_DB_BACKEND is sqlite, but LOOM_DB is not set: in a container it must" \
                   "be the absolute path of a file inside the volume, e.g. /data/loom.db"
        backend=sqlite ;;
    '')
        case "${LOOM_DATABASE_URL+url}${LOOM_DB+file}" in
            url) backend=postgresql ;;
            file) backend=sqlite ;;
            urlfile) refuse "LOOM_DATABASE_URL and LOOM_DB are both set: remove one" ;;
            *) refuse "no database is configured: set LOOM_DATABASE_URL (PostgreSQL)," \
                      "or LOOM_DB to the absolute path of a SQLite file inside a volume" ;;
        esac ;;
    *) refuse "LOOM_DB_BACKEND must be postgresql or sqlite" ;;
esac

if [ "$backend" = sqlite ]; then
    # Validate before handing an unvalidated string to a recursive chown running as root.
    # A bare `LOOM_DB=loom.db` would re-own /app (the venv and the server code) and put the
    # database on the container's own disk; `/loom.db` or `/data/../loom.db` would re-own
    # the whole container filesystem.
    # A URL is refused wherever it stands in the value: behind a `/` it is an absolute path,
    # and `mkdir` and `chown` would write its password into the volume and the process list.
    case "$LOOM_DB" in
        *://*) refuse "LOOM_DB must be a file path, not a URL: a PostgreSQL URL goes in" \
                      "LOOM_DATABASE_URL" ;;
        /*) ;;
        *) refuse "LOOM_DB must be an absolute path inside the volume, e.g. /data/loom.db" ;;
    esac
    DATA_DIR="${LOOM_DB%/*}"
    case "$LOOM_DB/" in
        */./* | */../* | *//) DATA_DIR= ;;
    esac
    if [ -z "$(printf %s "$DATA_DIR" | tr -d /)" ] || [ -d "$LOOM_DB" ]; then
        refuse "LOOM_DB must be the absolute path of a file in a directory of its own, with" \
               "no . or .. in it, e.g. /data/loom.db"
    fi
fi

if [ "$(id -u)" = "0" ]; then
    if [ "$backend" = sqlite ]; then
        # Fly creates a volume as root:root and attaches it at RUNTIME, so `COPY --chown`
        # in the Dockerfile cannot help: a process already running as `app` would take
        # Permission denied on its first write to /data. -R rather than the directory
        # alone, because a database put on the volume over `fly sftp` is written as root.
        mkdir -p "$DATA_DIR"
        chown -R app:app "$DATA_DIR"
    fi
    exec gosu app "$@"
fi

# Already unprivileged (an explicit `docker run --user`): nothing to hand over, and
# attempting the chown would abort under `set -e`.
exec "$@"
