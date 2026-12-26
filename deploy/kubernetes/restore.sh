#!/bin/sh
# restore.sh — restore a backup into a NEW volume (DESIGN.md D8, D24; docs/SERVER-GUIDE.md
# Part 3 §8b).
#
#   deploy/kubernetes/restore.sh <namespace> <backup-file>
#
# <backup-file> is a loom-<timestamp>.db on this machine, pulled from the cluster or from
# the off-cluster copy. It needs `kubectl` alone, and uses its current context.
#
# 1. It creates a claim, loom-data-restored-<UTC time>-<random>, with the size and storage
#    class of the claim the server uses now, or of `loom-data` when that one does not exist
#    (a new cluster, with an overlay that names a claim of the old one).
# 2. A one-off pod of the server's image receives the file there, and the file must pass
#    PRAGMA integrity_check. The pod also mounts the backups claim, read-only and unread:
#    the server needs both volumes at once, so the new one must be made where that one is.
# 3. It prints the claim's name. YOU put it in your overlay, apply and replace the pod: the
#    script does not switch the server, because the next `kubectl apply -k` would silently
#    switch it back.
#
# The running server and its volume are never touched. If anything fails, the script removes
# what this run created, and says so only when the cluster confirms it. It finds that by the
# label loom-restore-unfinished=<UTC time>-<random>, which a finished restore no longer has.
#
# `kill -9`, or a request that the cluster completes after the script gave up on it, can leave
# a pod and a claim behind. They still have the label. While no restore.sh is running:
#   kubectl -n <namespace> get pod,pvc -l loom-restore-unfinished
set -eu

die() {
  echo "restore.sh: $*" >&2
  exit 1
}

[ $# -eq 2 ] || die "usage: restore.sh <namespace> <backup-file>"
NS="$1" SRC="$2"
[ -f "$SRC" ] && [ -r "$SRC" ] || die "no readable backup file at $SRC"
SIZE="$(($(wc -c < "$SRC")))"

k() { kubectl -n "$NS" "$@"; }
# A field of the server's pod template; an object or a list comes back as JSON, which is YAML.
template() { k get statefulset loom -o "jsonpath={.spec.template.spec$1}"; }
claim_of() { echo ".volumes[?(@.name==\"$1\")].persistentVolumeClaim.claimName"; }
# A field of the server's pod, or nothing when there is no pod.
server_pod() { k get pod loom-0 --ignore-not-found -o "jsonpath={.spec$1}"; }

APPLIED="$(template "$(claim_of data)")" \
  || die "cannot read the StatefulSet loom in namespace $NS: install the server first (kubectl apply -k)"
BACKUPS="$(template "$(claim_of backups)")"
IMAGE="$(template '.containers[?(@.name=="loom")].image')"
# The claim the pod mounts, which is not the applied one between an apply and the pod's
# replacement (`OnDelete`).
MOUNTED="$(server_pod "$(claim_of data)")"
NODE="$(server_pod .nodeName)"
CURRENT="${MOUNTED:-$APPLIED}"
# "Uses" as in `kubectl describe pvc`: the pod names the claim.
state() {
  if ! now="$(server_pod "$(claim_of data)" 2>/dev/null)"; then echo "the state of loom-0 could not be read"
  elif [ "$LIKE" != "$CURRENT" ]; then echo "the server waits for $CURRENT, which does not exist here"
  elif [ -n "$now" ]; then echo "loom-0 still uses $now"
  else echo "there is no pod loom-0, and the applied files name $APPLIED"; fi
}

LIKE=""
for candidate in "$CURRENT" "$APPLIED" loom-data; do
  [ -n "$LIKE" ] || LIKE="$(k get pvc "$candidate" --ignore-not-found -o 'jsonpath={.metadata.name}')"
done
[ -n "$LIKE" ] || die "neither $CURRENT nor loom-data exists in namespace $NS: run kubectl apply -k first"
claim() { k get pvc "$LIKE" -o "jsonpath={$1}" || die "cannot read the claim $LIKE"; }
STORAGE="$(claim .spec.resources.requests.storage)"
CLASS="$(claim .spec.storageClassName)"
if [ -n "$CLASS" ]; then
  CLASS="storageClassName: \"$CLASS\""
else
  # An explicit "" (volumes made by hand) is not the same as none (the default class). A read
  # that fails ends the script here: a guess could put the database on another kind of disk.
  CLAIM_SPEC="$(claim .spec)"
  case "$CLAIM_SPEC" in
    *'"storageClassName":""'*) CLASS='storageClassName: ""' ;;
  esac
fi

RUN="$(od -An -N5 -tx1 /dev/urandom | tr -d ' \n')"
[ "${#RUN}" -eq 10 ] || die "cannot read /dev/urandom"
ID="$(date -u +%Y%m%dt%H%M%Sz)-$RUN"
NEW="loom-data-restored-$ID"
POD="loom-restore-$ID"
UNFINISHED="loom-restore-unfinished"
TAKEN="$(k get "pvc/$NEW" "pod/$POD" --ignore-not-found -o name)"
[ -z "$TAKEN" ] || die "$TAKEN already exists: run it again"

# While the server runs, a ReadWriteOnce backups volume can be mounted on its node only, and
# that node already satisfies the server's scheduling rules. Otherwise those rules apply.
FIELDS="securityContext imagePullSecrets tolerations"
SPEC=""
if [ -n "$NODE" ]; then
  SPEC="
  affinity: {nodeAffinity: {requiredDuringSchedulingIgnoredDuringExecution: {nodeSelectorTerms: [
    {matchFields: [{key: metadata.name, operator: In, values: [\"$NODE\"]}]}]}}}"
else
  FIELDS="$FIELDS nodeSelector affinity"
fi
for field in $FIELDS; do
  value="$(template ".$field")"
  [ -z "$value" ] || SPEC="$SPEC
  $field: $value"
done

RESTORE_PY='
import os, shutil, sqlite3, sys
db, size = os.environ["LOOM_DB"], int(sys.argv[1])
data = os.path.dirname(db)
if set(os.listdir(data)) - {"lost+found"}:
    sys.exit(f"restore.sh: {data} is not empty: a restore goes into a NEW volume only")
tmp = os.path.join(data, ".restore.db.tmp")
with open(tmp, "wb") as f:
    shutil.copyfileobj(sys.stdin.buffer, f)
    f.flush()
    os.fsync(f.fileno())
if os.path.getsize(tmp) != size:
    sys.exit(f"restore.sh: only {os.path.getsize(tmp)} of {size} bytes arrived")
os.chmod(tmp, 0o600)
counts = {}
try:
    conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    try:
        result = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        if result == ["ok"]:
            for table in ("users", "projects", "entries"):
                counts[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()
except sqlite3.Error as exc:
    result = [f"not a Loom database: {exc}"]
if result != ["ok"]:
    sys.exit("restore.sh: the backup does not pass integrity_check (" + "; ".join(result[:5]) + ")")
os.replace(tmp, db)
fd = os.open(data, os.O_RDONLY)
os.fsync(fd)
os.close(fd)
print("restore.sh: restored " + ", ".join(f"{n} {t}" for t, n in counts.items()))
'

# The volumes made for the new claim that still exist, each with its reclaim policy. They are
# cluster-wide objects, which an account with rights on one namespace cannot list.
volumes() {
  kubectl get pv -o "jsonpath={range .items[?(@.spec.claimRef.name==\"$NEW\")]}{.metadata.name}={.spec.persistentVolumeReclaimPolicy} {end}"
}

CREATING="" READY=""
cleanup() {
  trap '' HUP INT TERM
  [ -z "$READY" ] || return 0
  if [ -z "$CREATING" ]; then
    echo "restore.sh: nothing was changed: $(state)" >&2
    return 0
  fi
  k delete pod,pvc -l "$UNFINISHED=$ID" --timeout=90s >/dev/null \
    && LEFT="$(k get pod,pvc -o name)" || LEFT="unknown, $ID"
  case "$LEFT" in *"$ID"*)
    echo "restore.sh: the server was not changed ($(state)), but the CLEANUP FAILED: the claim $NEW and the pod $POD may still exist, with a copy of the logbook. Remove them:" >&2
    echo "restore.sh:     kubectl -n $NS delete pod/$POD pvc/$NEW --ignore-not-found" >&2
    return 0 ;;
  esac
  # The claim is gone. Its disk goes a moment later, or never: the storage class decides.
  tries=0
  while LEFT="$(volumes 2>/dev/null)" || LEFT="unknown"; [ -n "$LEFT" ]; do
    case "$LEFT" in unknown | *=Retain*) break ;; esac
    tries=$((tries + 1))
    [ "$tries" -lt 30 ] || break
    sleep 1
  done
  case "$LEFT" in
    '') echo "restore.sh: nothing was changed: $(state), and nothing is left of $NEW" >&2 ;;
    unknown) echo "restore.sh: the server was not changed ($(state)), and the claim $NEW is gone. This account cannot list volumes: if the storage class retains them, a disk with a copy of the logbook is left" >&2 ;;
    *) echo "restore.sh: the server was not changed ($(state)), and the claim $NEW is gone, but NOT ITS VOLUME ($LEFT), which can hold a copy of the logbook. Delete it with kubectl delete pv, and its disk at the storage" >&2 ;;
  esac
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

echo "restore.sh: restoring $SRC into the new claim $NEW ($(state))"
CREATING=yes
k create -f - >/dev/null <<YAML
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: $NEW
  labels: {app.kubernetes.io/name: loom, $UNFINISHED: "$ID"}
spec:
  accessModes: [ReadWriteOnce]
  $CLASS
  resources: {requests: {storage: $STORAGE}}
---
apiVersion: v1
kind: Pod
metadata:
  name: $POD
  labels: {app.kubernetes.io/name: loom-restore, $UNFINISHED: "$ID"}
spec:
  restartPolicy: Never
  activeDeadlineSeconds: 3600
  terminationGracePeriodSeconds: 1
  automountServiceAccountToken: false$SPEC
  containers:
    - name: restore
      image: $IMAGE
      command: ["sleep", "3600"]
      env:      # the server's own path: the image names no database
        - {name: LOOM_DB, valueFrom: {configMapKeyRef: {name: loom-config, key: LOOM_DB}}}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: [ALL]}
      volumeMounts:
        - {name: data, mountPath: /data}
        - {name: backups, mountPath: /backups, readOnly: true}
  volumes:
    - name: data
      persistentVolumeClaim: {claimName: $NEW}
    - name: backups
      persistentVolumeClaim: {claimName: $BACKUPS}
YAML
k wait --for=condition=Ready "pod/$POD" --timeout=300s >/dev/null || die "the pod $POD did not start: $(
  k get pod "$POD" -o 'jsonpath={.status.conditions[?(@.type=="PodScheduled")].message} {.status.containerStatuses[0].state.waiting.reason}')"
k exec -i "$POD" -- python -c "$RESTORE_PY" "$SIZE" < "$SRC"
k delete pod "$POD" --timeout=90s >/dev/null || echo "restore.sh: the pod $POD could not be removed. Remove it, or it runs for up to an hour, and longer if its node does not answer: kubectl -n $NS delete pod $POD" >&2
trap '' HUP INT TERM        # from here on the restore is finished, and must say so
k label pvc "$NEW" "$UNFINISHED-" >/dev/null || die "cannot take the label $UNFINISHED off $NEW"
READY=yes

cat <<NEXT
restore.sh: $NEW is ready. To put the server on it, in your kustomization.yaml:
restore.sh:     claimName: $APPLIED   ->   claimName: $NEW
restore.sh: then: kubectl apply -k . && kubectl -n $NS delete pod loom-0 --ignore-not-found
NEXT
if [ "$LIKE" = "$CURRENT" ]; then
  echo "restore.sh: $CURRENT is untouched; delete it with kubectl once the drill passes (RUNBOOK §3c)"
fi
