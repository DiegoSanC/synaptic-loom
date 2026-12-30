#!/usr/bin/env bash
# pull.sh — copy the server's new backups out of the cluster (DESIGN.md D24;
# docs/SERVER-GUIDE.md Part 3 §8a). It runs on ANOTHER machine, from cron.
#
#   pull.sh [<directory>]          default ~/loom-offsite
#
# It needs bash, `kubectl`, and the kubeconfig of the account in backup-puller.example.yaml.
#
# - It fetches the backups that are not in the directory, the newest first, one by one. A copy
#   gets its name only when its size and SHA-256 are the server's and it is a whole SQLite
#   file. Until then it is a hidden file next to the others.
# - A good copy is never replaced: whoever takes the server cannot change it from there. "Good"
#   is judged on this machine alone, by the size that a SQLite file states in its own header.
#   A copy that fails that (a disk that was full, a power cut) is fetched again.
# - It fails, with a line on stderr that cron can mail, when the newest backup ON THE SERVER is
#   too old, when the server does not answer, when time is up, and when a copy is damaged. The
#   age is the UTC time in the backup's name, so nothing that happens here can hide it.
# - It deletes old copies only when a recent one is here, and never the newest. A file whose
#   name is not exactly one that backup.sh gives (a copy you renamed) is not deleted or checked.
#   The one exception is this script's own unfinished copy: a file `.loom-pull.` with six letters
#   or digits after it, in the directory itself, goes after a day.
# - It replaces only a damaged copy: a regular file with exactly a backup's name. If something
#   else has the name, or has it in another case on a disk that ignores the case (macOS), the
#   script fails, and leaves that and the old copies as they are. It looks before a copy arrives
#   and again just before the `mv`. An instant remains between the two. `mv -n` protects what
#   takes the name then, but not a broken link on macOS, and not what replaces a damaged copy.
#
# Environment:
#   LOOM_PULL_MAX_AGE_H   the alert: LOOM_BACKUP_INTERVAL + the time between two pulls + 1,
#                         in hours (default 13)
#   LOOM_PULL_KEEP_DAYS   how long this machine keeps a copy (default 30)
#   LOOM_PULL_TIMEOUT_S   the longest that one run waits for the server (default 3600). What
#                         arrived before that stays, and the next run fetches the rest
#   LOOM_PULL_KUBECONFIG  default ~/.kube/loom-pull.kubeconfig
set -euo pipefail
umask 077
export LC_ALL=C PATH="$PATH:/usr/local/bin:/opt/homebrew/bin"    # cron's own PATH is short

DEST="${1:-$HOME/loom-offsite}"
MAX_AGE_H="${LOOM_PULL_MAX_AGE_H:-13}"
KEEP_DAYS="${LOOM_PULL_KEEP_DAYS:-30}"
TIMEOUT_S="${LOOM_PULL_TIMEOUT_S:-3600}"
KUBECONFIG_FILE="${LOOM_PULL_KUBECONFIG:-$HOME/.kube/loom-pull.kubeconfig}"

# The whole name that backup.sh gives a backup. No other file is fetched, checked or deleted.
BACKUP_NAME='^loom-[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\.db$'
shopt -u nocasematch      # bash can take it from the environment, and the case is part of the name

SAID="" PART="" BAD="" TAKEN=""
say() { echo "loom-pull: $*" >&2; SAID=yes; }
fail() { say "FAILED: $*"; exit 1; }
finish() {
  local status=$?
  [ -z "$PART" ] || rm -f -- "$PART"
  [ "$status" -eq 0 ] || [ -n "$SAID" ] || say "FAILED (exit $status)"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM

[[ "$MAX_AGE_H/$KEEP_DAYS/$TIMEOUT_S" =~ ^[0-9]+/[0-9]+/[0-9]+$ ]] \
  || fail "LOOM_PULL_MAX_AGE_H, LOOM_PULL_KEEP_DAYS and LOOM_PULL_TIMEOUT_S must be whole numbers"

# The name a backup taken <n> hours from now would have (GNU date, then BSD and macOS date).
at() { date -u -d "$1 hours" +loom-%Y%m%dT%H%M%S 2>/dev/null || date -u -v"$1H" +loom-%Y%m%dT%H%M%S; }

# Run a command in the backup container, with $1 as its own $1. It is stopped at the deadline
# of the whole run: a connection that hangs must not keep the alert from being printed.
server() {
  local command="$1" job pause=0.02 polls=0
  kubectl --kubeconfig "$KUBECONFIG_FILE" exec loom-0 -c backup -- sh -c "$command" sh "${2:-}" &
  job=$!
  while kill -0 "$job" 2>/dev/null; do
    if [ "$SECONDS" -ge "$TIMEOUT_S" ]; then
      kill -9 "$job" 2>/dev/null || true
      wait "$job" 2>/dev/null || true
      say "no complete answer from the server in $TIMEOUT_S s"
      return 1
    fi
    sleep "$pause"
    [ "$((polls += 1))" -lt 50 ] || pause=1       # most answers are short, a copy is not
  done
  wait "$job"
}

size() { echo "$(($(wc -c < "$1")))"; }
sha256() { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi < "$1"; }

# Is this a whole SQLite file? Its header has the page size (bytes 16-17, 1 means 65536) and
# the number of pages (bytes 28-31).
whole() {
  local b page
  [ -f "$1" ] || return 1
  # shellcheck disable=SC2207
  b=($(od -An -v -tu1 -N100 "$1"))
  [ "${#b[@]}" -eq 100 ] || return 1
  [ "${b[*]:0:16}" = "83 81 76 105 116 101 32 102 111 114 109 97 116 32 51 0" ] || return 1
  page=$((b[16] * 256 + b[17]))
  [ "$page" -ne 1 ] || page=65536
  [ "$((page * (((b[28] * 256 + b[29]) * 256 + b[30]) * 256 + b[31])))" -eq "$(size "$1")" ]
}

# What does the disk find under a backup's name: `nothing`, a regular `file` with exactly that
# name, an `alias` (its name has another case, and the disk ignores that), or `other` (a
# directory, a link)? The list of the directory has each name as it is written.
found() {
  local entry
  [ -e "$DEST/$1" ] || [ -L "$DEST/$1" ] || { echo nothing; return; }
  for entry in "$DEST"/*; do
    [[ "${entry##*/}" = "$1" ]] || continue
    if [ -f "$entry" ] && ! [ -L "$entry" ]; then echo file; else echo other; fi
    return
  done
  echo alias
}

refuse() {
  say "FAILED: $1 cannot be here: something else has that name, or has it in another case on a" \
      "disk that ignores the case. Give that another name. Until then no old copy is deleted."
  TAKEN=yes
}

# Give the copy in $PART its name. $2 is what found() said before the copy arrived, $3 its sum.
store() {
  local name="$1" before="$2" sum="$3"
  case "$(found "$name")/$before" in
    nothing/*) mv -n -- "$PART" "$DEST/$name" || true ;;
    file/file) whole "$DEST/$name" || mv -f -- "$PART" "$DEST/$name" ;;
  esac
  # `mv -n` exits 0 when it moves nothing, and it moves INTO a directory: only the result counts.
  # The same content under the name is another pull that was faster.
  case "$(found "$name")" in
    file)
      if ! [ -e "$PART" ] || [ "$(sha256 "$DEST/$name" | cut -d' ' -f1)" = "$sum" ]; then
        rm -f -- "$PART"
        return
      fi ;;
    nothing) fail "$name arrived and could not be stored" ;;
  esac
  rm -f -- "$PART"
  [ ! -d "$DEST/$name" ] || rm -f -- "$DEST/$name/${PART##*/}"
  refuse "$name"
}

fetch() {
  local name="$1" before="$2" facts want sum
  # shellcheck disable=SC2016
  facts="$(server 'cd "$LOOM_BACKUP_DIR" && if [ -e "$1" ]; then wc -c < "$1"; sha256sum < "$1"; fi' "$name")" \
    || fail "the server gave no size and checksum for $name"
  [ -n "$facts" ] || return 0             # its own retention deleted it a moment ago
  read -r want sum _ <<< "$(echo $facts)"
  PART="$(mktemp "$DEST/.loom-pull.XXXXXX")"
  # shellcheck disable=SC2016
  server 'cat "$LOOM_BACKUP_DIR/$1"' "$name" > "$PART" || fail "$name did not arrive"
  if [ "$(size "$PART")" = "$want" ] && [ "$(sha256 "$PART" | cut -d' ' -f1)" = "$sum" ] && whole "$PART"; then
    sync "$PART"
    store "$name" "$before" "$sum"
  else
    say "FAILED: $name arrived damaged ($(size "$PART") of $want bytes) and was not kept"
    BAD=yes
    rm -f -- "$PART"
  fi
  PART=""
}

mkdir -p "$DEST" || fail "cannot use $DEST: it is not a directory, and cannot become one"
chmod 700 "$DEST" || fail "cannot use $DEST: its mode cannot become 700"
# What a killed run left: exactly the names that `mktemp` makes in fetch(). `/.` because $DEST
# can be a link to the directory.
x='[[:alnum:]]'
find "$DEST/." -mindepth 1 -maxdepth 1 -type f -name ".loom-pull.$x$x$x$x$x$x" -mtime +0 \
  -exec rm -f -- {} +

# shellcheck disable=SC2016
listing="$(server 'ls "$LOOM_BACKUP_DIR"')" || fail "cannot list the backups on the server"
# Only names that backup.sh gives, because they become file names here. The newest first: they
# sort by the time of the backup.
names="$(grep -E "$BACKUP_NAME" <<< "$listing" | sort -r)" || names=""
ahead="$(at +1)" fresh="$(at "-$MAX_AGE_H")" expired="$(at "-$((KEEP_DAYS * 24))")"
newest=""
for name in $names; do      # a name from the future (a clock that was wrong) proves nothing
  [[ "$name" > "$ahead" ]] || { newest="$name"; break; }
done

for name in $names; do
  [[ "$name" = "$newest" || "$name" > "$expired" ]] || continue
  here="$(found "$name")"
  case "$here" in
    alias) refuse "$name" ;;
    other) whole "$DEST/$name" || refuse "$name" ;;      # a link to a good copy is a good copy
    *) whole "$DEST/$name" || fetch "$name" "$here" ;;
  esac
done

if [[ "$newest" < "$fresh" ]]; then
  say "NO NEW BACKUP: the newest one on the server is ${newest:-missing}, and it must be at most" \
      "$MAX_AGE_H h old. Nothing was deleted here."
  exit 1
fi
[ -z "$TAKEN" ] || exit 1
whole "$DEST/$newest" || fail "$newest, the newest backup, is not here. Nothing was deleted here."
for file in "$DEST"/loom-*.db; do
  name="${file##*/}"
  [[ "$name" =~ $BACKUP_NAME ]] || continue
  if [[ "$name" != "$newest" && ! "$name" > "$expired" ]]; then
    rm -f -- "$file"
  elif ! whole "$file"; then
    say "FAILED: $file is damaged, and the server has no good copy of it. Delete it."
    BAD=yes
  fi
done
[ -z "$BAD" ]
