"""FROZEN GOAL — D24: the server on Kubernetes, its backups and the restore.
Read-only to implementers.

Oracle properties: the REAL boundary (AGENTS.md §10). The manifests under test are the
repo's own ``deploy/kubernetes``, applied with ``kubectl apply -k`` to a real cluster (k3s in
a container, and a second node for the restore) that runs images built from the repo's own
``Dockerfile``. The upgrade, the pull, the policy check, the clean-up of a full volume and the
drill are the commands that ``docs/SERVER-GUIDE.md`` and ``docs/RUNBOOK.md`` PRINT, extracted
from the page and run.
The operator's directory is made from the repo's own ``*.example.yaml`` files: this wave
changes only the placeholders the guide tells an operator to change, and fails if one is
missing. The ingress controller (Traefik), the network-policy controller and the volume
provisioner are the ones k3s ships. TLS to the ingress is verified against a certificate
made for the run.

What it proves (the D8 and D17 requirements on this topology):

* the rendered manifests and every example are schema-valid; there is one replica, no
  rolling update, no root, no writable root filesystem, no secret value;
* the manifests select SQLite by ``LOOM_DB`` alone (D28), and a PostgreSQL URL next to it
  stops the server and the backup before either touches a database;
* the server runs in a namespace that enforces the ``restricted`` Pod Security Standard;
* behind an ingress controller each client is keyed by its own address, a forged
  ``X-Forwarded-For`` is ignored, only the controller's pods reach the server, and the check
  the guide prints tells an enforced policy from one that is not;
* a client that uses up its own allowance on ``/api/health`` does not touch the probes;
* an upgrade to a derived image that adds a server plugin (D21) takes its backup first, stops
  when that backup fails, and never runs two pods;
* a backup is verified, private and can be pulled out of the cluster, from bash and zsh and
  the way cron runs it, by an account that can only exec into the pod; a destination that is
  full never keeps part of a copy; a failing backup is
  logged and retried after 60 s, and does not take the server out of service;
* ``restore.sh`` refuses a bad file without a trace, removes what it created and nothing else,
  says so only when it is true, and otherwise fills a NEW volume of the same class and size,
  where the server can mount it together with the backups: with two nodes, with no server
  running, and in a cluster where the claim the overlay names does not exist;
* the drill passes on the restored server and fails on the one it replaced, while the volume
  that one ran on stays byte for byte as it was.

Not here: a lost node, zonal or network disks, SELinux, a controller other than Traefik.
``test_goal_u_offcluster_pull.py`` has the pull's alert over weeks, ``test_goal_u_cleanup.py``
the clean-up of this wave itself (`_u_reaper.py`).

It needs Docker and nothing else: ``kubectl`` is the one in the pinned k3s image and
``kubeconform`` runs from its own pinned image. So no kubeconfig of the host is ever read
and no other cluster can be touched. Under ``LOOM_GATE=1`` a missing Docker is a FAILURE,
not a skip (the wave-m discipline). The run picks a free subnet inside 172.16.0.0/12 for its
nodes, so two runs can share a host. Every product value asserted here is a literal; nothing
is imported from the stack.

Run: .venv/bin/python -m pytest test/waves/u/test_goal_d24_kubernetes.py -q
"""
from __future__ import annotations

import hashlib
import http.server
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _goalkit as kit  # noqa: E402
import _u_docs as docs  # noqa: E402
from _u_reaper import LABEL, reaped  # noqa: E402

REPO_ROOT = kit.REPO_ROOT
KUBE_DIR = REPO_ROOT / "deploy" / "kubernetes"
DOCKERFILE = REPO_ROOT / "Dockerfile"
CLIENT = Path(__file__).with_name("fixtures") / "client.py"

LOOM_GATE = os.environ.get("LOOM_GATE") == "1"

K3S_IMAGE = ("rancher/k3s:v1.36.8-k3s1"
             "@sha256:be6b5f16c4979560eb7a6450470bff646e84e7c1f00d6cfc473c6c0894b2a834")
KUBECONFORM_IMAGE = ("ghcr.io/yannh/kubeconform:v0.8.0"
                     "@sha256:faffaf43f95aa6425306e1ab8d6fcad72acb9049158f38e574c085ea1ec0f64e")
SCHEMA_VERSION = "1.36.0"

# --------------------------------------------------------------------------- #
# Contract literals (duplicated, never imported)                               #
# --------------------------------------------------------------------------- #
NS = "loom"                                          # overlay.example.yaml namespace
POD, SERVER, BACKUP = "loom-0", "loom", "backup"
DATA_CLAIM, BACKUPS_CLAIM = "loom-data", "loom-backups"
IMAGE_NAME = "registry.example.com/loom-server"      # the placeholder image
APP_ID = 999                                         # Dockerfile `useradd --system app`
DB_PATH = "/data/loom.db"                            # configmap.yaml; the image has none (D28)
BACKUP_SH = "/app/server/backup.sh"
GRACE_S, MIN_SHUTDOWN_HEADROOM_S = 30, 5             # wave m's headroom rule
HEALTH_LIMIT_PER_MIN = 120                           # DESIGN.md §6.2
AUTH_FAILURE_LIMIT = 10                              # DESIGN.md §6.2
DOMAIN = "loom.example.com"
PLACEHOLDER_PROXIES = "192.0.2.0/24"                 # RFC 5737: matches no real proxy
CONFIG = {                                           # configmap.yaml
    "LOOM_DB": DB_PATH,
    "LOOM_PUBLIC_URL": f"https://{DOMAIN}",
    "LOOM_CLIENT_IP_SOURCE": "peer",
    "FORWARDED_ALLOW_IPS": "127.0.0.1",
    "LOOM_BACKUP_DIR": "/backups/loom",
    "LOOM_BACKUP_INTERVAL": "6h",                    # D18's defaults: 56 x 6 h = 14 days
    "LOOM_BACKUP_KEEP": "56",
    "LOOM_SERVER_PY": "/app/.venv/bin/python",
}
OPTIONAL_SETTINGS = (                                # read by the server, defaulted there
    "LOOM_AUTH_EVENTS_RETENTION_DAYS", "LOOM_DEVICE_TOKEN_TTL_S", "LOOM_SETUP_CODE_TTL_S",
    "LOOM_UI_LOGIN_CODE_TTL_S", "LOOM_UI_SESSION_TTL_S")
EXAMPLES = ("overlay", "ingress", "networkpolicy", "backup-puller", "secret")
PULLER = f"system:serviceaccount:{NS}:loom-pull"     # backup-puller.example.yaml
BACKUP_NAME = re.compile(r"loom-\d{8}T\d{6}\.\d{6}Z\.db")
RESTORED_CLAIM = re.compile(r"loom-data-restored-\d{8}t\d{6}z-[0-9a-f]{10}")
CONTROLLER_NS, CONTROLLER = "kube-system", "traefik"  # where and what k3s ships
# The operator's choice, not the default. The name is a legal one that YAML reads as "none".
DATA_CLASS, DATA_SIZE = "null", "2Gi"
RETRY_S = 60                                         # statefulset.yaml's backup loop
GOAL_REMOTE = "git@github.com:example-group/goal-u.git"
FIRST, SECOND = "zebrafirstmarker", "zebrasecondmarker"  # one FTS token each
LOCAL = "http://127.0.0.1:8080"


def _require_docker() -> None:
    if shutil.which("docker") is not None:
        return
    reason = "the Kubernetes goal runs a real cluster in a Docker container"
    if LOOM_GATE:
        pytest.fail(f"LOOM_GATE=1 forbids skipping — {reason}")
    pytest.skip(reason)


def _docker(*args: str, input: bytes | None = None,
            timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, input=input, timeout=timeout)


def _out(done: subprocess.CompletedProcess) -> str:
    return (done.stdout + done.stderr).decode(errors="replace")


def _ok(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 0, _out(done)[-3000:]
    return done.stdout.decode()


def _json_stream(text: str) -> list[dict]:
    decoder, found, at = json.JSONDecoder(), [], 0
    while at < len(text.rstrip()):
        value, at = decoder.raw_decode(text, at)
        found.append(value)
        while at < len(text) and text[at].isspace():
            at += 1
    return found


def _replace(path: Path, *pairs: tuple[str, str]) -> None:
    """An operator's edit: each placeholder must be there, exactly once."""
    text = path.read_text(encoding="utf-8")
    for old, new in pairs:
        assert text.count(old) == 1, f"{old!r} must be in {path.name} exactly once"
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def _operator_dir(root: Path) -> Path:
    """What the guide has an operator make: a clone and, next to it, a directory of their
    own with the examples copied in."""
    shutil.copytree(KUBE_DIR, root / "loom" / "deploy" / "kubernetes")
    site = root / "loom-site"
    site.mkdir()
    for name in EXAMPLES:
        target = "kustomization" if name == "overlay" else name
        shutil.copyfile(KUBE_DIR / f"{name}.example.yaml", site / f"{target}.yaml")
    return site


# --------------------------------------------------------------------------- #
# The manifests as kubectl renders them                                        #
# --------------------------------------------------------------------------- #
@dataclass
class Rendered:
    base_yaml: bytes
    base: list[dict]
    site_yaml: bytes
    site: list[dict]
    secret: list[dict]


def _one(objects: list[dict], kind: str, name: str | None = None) -> dict:
    found = [o for o in objects
             if o["kind"] == kind and name in (None, o["metadata"]["name"])]
    assert len(found) == 1, f"expected one {kind} {name or ''}: {found}"
    return found[0]


@pytest.fixture(scope="session")
def rendered(tmp_path_factory) -> Rendered:
    _require_docker()
    root = tmp_path_factory.mktemp("goal-u-render")
    _operator_dir(root)

    def kubectl(*args: str, input: bytes | None = None) -> bytes:
        done = _docker("run", "--rm", "-i", "--network", "none", "-v", f"{root}:/w:ro",
                       "--entrypoint", "kubectl", K3S_IMAGE, *args, input=input)
        assert done.returncode == 0, _out(done)
        return done.stdout

    def as_json(manifests: bytes) -> list[dict]:
        # `--local` never contacts a server; the annotation is the price of the conversion.
        return _json_stream(kubectl("annotate", "--local", "-f", "-", "-o", "json",
                                    "goal=u", input=manifests).decode())

    base = kubectl("kustomize", "/w/loom/deploy/kubernetes")
    site = kubectl("kustomize", "/w/loom-site")
    secret = (KUBE_DIR / "secret.example.yaml").read_bytes()
    return Rendered(base, as_json(base), site, as_json(site), as_json(secret))


def _pod_spec(objects: list[dict]) -> dict:
    return _one(objects, "StatefulSet")["spec"]["template"]["spec"]


def _containers(objects: list[dict]) -> dict[str, dict]:
    return {c["name"]: c for c in _pod_spec(objects)["containers"]}


def test_every_manifest_is_schema_valid(rendered):
    secret = (KUBE_DIR / "secret.example.yaml").read_bytes()
    everything = b"\n---\n".join([rendered.base_yaml, rendered.site_yaml, secret])
    done = _docker("run", "--rm", "-i", KUBECONFORM_IMAGE, "-strict", "-summary", "-output",
                   "json", "-kubernetes-version", SCHEMA_VERSION, "-", input=everything)
    assert done.returncode == 0, _out(done)
    summary = json.loads(done.stdout)["summary"]
    assert summary["valid"] == len(rendered.base) + len(rendered.site) + len(rendered.secret)
    assert summary["skipped"] == summary["invalid"] == summary["errors"] == 0, summary


def test_one_replica_and_no_update_that_overlaps_two_pods(rendered):
    for objects in (rendered.base, rendered.site):
        kinds = {o["kind"] for o in objects}
        assert not kinds & {"Deployment", "ReplicaSet", "DaemonSet", "Job", "CronJob", "Pod",
                            "HorizontalPodAutoscaler"}, kinds
        spec = _one(objects, "StatefulSet", "loom")["spec"]
        assert spec["replicas"] == 1
        # A StatefulSet with no strategy means RollingUpdate, so it must say otherwise.
        assert spec["updateStrategy"] == {"type": "OnDelete"}
    assert b"RollingUpdate" not in rendered.base_yaml + rendered.site_yaml


def test_the_database_and_the_backups_have_a_claim_each(rendered):
    claims = {o["metadata"]["name"]: o["spec"] for o in rendered.base
              if o["kind"] == "PersistentVolumeClaim"}
    assert set(claims) == {DATA_CLAIM, BACKUPS_CLAIM}
    assert all(c["accessModes"] == ["ReadWriteOnce"] for c in claims.values()), claims
    # A claim template cannot be repointed, and a restore goes into a NEW volume (D8).
    assert not _one(rendered.base, "StatefulSet")["spec"].get("volumeClaimTemplates")
    volumes = {v["name"]: v for v in _pod_spec(rendered.base)["volumes"]}
    mounts = {name: {m["mountPath"]: volumes[m["name"]] for m in c["volumeMounts"]}
              for name, c in _containers(rendered.base).items()}
    data = {"name": "data", "persistentVolumeClaim": {"claimName": DATA_CLAIM}}
    assert mounts[SERVER]["/data"] == mounts[BACKUP]["/data"] == data
    assert mounts[BACKUP]["/backups"]["persistentVolumeClaim"]["claimName"] == BACKUPS_CLAIM
    assert set(mounts[SERVER]) == {"/data", "/tmp"}, "the server has no use for the backups"
    assert all("emptyDir" in m["/tmp"] for m in mounts.values())


def test_every_container_is_unprivileged(rendered):
    pod = _pod_spec(rendered.base)
    security = pod["securityContext"]
    assert security["runAsNonRoot"] is True
    assert security["runAsUser"] == security["runAsGroup"] == security["fsGroup"] == APP_ID
    assert security["seccompProfile"] == {"type": "RuntimeDefault"}
    assert pod["automountServiceAccountToken"] is False
    assert not pod.get("initContainers")
    for name, container in _containers(rendered.base).items():
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]}}, name
        assert container["resources"]["requests"].keys() == {"cpu", "memory"}, name
        assert "memory" in container["resources"]["limits"], name


def test_probes_ask_health_over_loopback_far_below_its_rate_limit(rendered):
    """Over loopback, so that no client shares the probes' allowance; the live half is
    `test_a_client_cannot_use_up_the_allowance_of_the_probes`."""
    server = _containers(rendered.base)[SERVER]
    [port] = server["ports"]
    assert port["containerPort"] == 8080
    per_minute = 0
    for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
        assert not {"httpGet", "tcpSocket", "grpc"} & set(server[probe]), probe
        interpreter, flag, script = server[probe]["exec"]["command"]
        assert (interpreter, flag) == ("python", "-c")
        assert '"127.0.0.1", 8080' in script and '"/api/health"' in script, probe
        per_minute += 60 / server[probe]["periodSeconds"]
    assert per_minute <= HEALTH_LIMIT_PER_MIN / 2, "the probes share one address's allowance"
    # Only the server's own health may restart the server.
    assert not {"livenessProbe", "readinessProbe", "startupProbe"} & set(
        _containers(rendered.base)[BACKUP])


@pytest.mark.parametrize("answer, healthy", [(200, True), (503, False), (429, False),
                                             (None, False)])
def test_a_probe_succeeds_only_when_the_server_answers_200(rendered, answer, healthy):
    """The probe's own program, against a server that gives one answer, or none at all."""
    port = kit.find_free_port()

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(answer if self.path == "/api/health" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Answer) if answer else None
    if server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
            _, flag, script = _containers(rendered.base)[SERVER][probe]["exec"]["command"]
            assert script.count("8080") == 1
            done = subprocess.run([sys.executable, flag, script.replace("8080", str(port))],
                                  capture_output=True, timeout=30)
            assert (done.returncode == 0) is healthy, (probe, answer, _out(done))
    finally:
        if server:
            server.shutdown()
            server.server_close()


def test_the_grace_period_covers_the_graceful_shutdown_window(rendered):
    assert _pod_spec(rendered.base)["terminationGracePeriodSeconds"] == GRACE_S
    cmd = re.search(r"--timeout-graceful-shutdown\",\s*\"(\d+)\"", DOCKERFILE.read_text())
    assert cmd, "the Dockerfile CMD must set --timeout-graceful-shutdown"
    assert GRACE_S - int(cmd.group(1)) >= MIN_SHUTDOWN_HEADROOM_S
    server = _containers(rendered.base)[SERVER]
    assert not {"command", "args", "lifecycle"} & set(server), "the image's own CMD runs"


def test_settings_come_from_the_configmap_and_secrets_only_from_a_secret(rendered):
    assert _one(rendered.base, "ConfigMap", "loom-config")["data"] == CONFIG
    text = (KUBE_DIR / "configmap.yaml").read_text(encoding="utf-8")
    for name in OPTIONAL_SETTINGS:
        assert re.search(rf"^  # {name}: \"\d+\"$", text, re.M), f"{name} must be documented"
    containers = _containers(rendered.base)
    config = {"configMapRef": {"name": "loom-config"}}
    assert containers[SERVER]["envFrom"] == [
        config, {"secretRef": {"name": "loom-secrets", "optional": True}}]
    assert containers[BACKUP]["envFrom"] == [config], "the backup needs no secret"
    assert not any("env" in c for c in containers.values()), "no setting outside the two"
    assert all(o["kind"] != "Secret" for o in rendered.base)


def test_the_backup_container_is_backup_sh_on_the_servers_own_image(rendered):
    containers = _containers(rendered.base)
    assert set(containers) == {SERVER, BACKUP}
    assert containers[BACKUP]["image"] == containers[SERVER]["image"]
    shell, flag, script = containers[BACKUP]["command"]
    assert (shell, flag) == ("/bin/sh", "-c")
    assert re.findall(r"\S*backup\.sh.*?(?= &)", script) == [
        f'{BACKUP_SH} --every "$LOOM_BACKUP_INTERVAL"'], script
    assert not containers[BACKUP].get("args") and not containers[BACKUP].get("ports")


def test_the_operators_image_replaces_the_placeholder_in_both_containers(rendered):
    for objects in (rendered.base, rendered.site):
        assert {c["image"] for c in _pod_spec(objects)["containers"]} == {f"{IMAGE_NAME}:0.1.0"}
    assert IMAGE_NAME in (KUBE_DIR / "overlay.example.yaml").read_text(encoding="utf-8")


def test_the_service_is_internal_and_the_ingress_publishes_it(rendered):
    service = _one(rendered.base, "Service", "loom")["spec"]
    assert service.get("type", "ClusterIP") == "ClusterIP"
    labels = _one(rendered.base, "StatefulSet")["spec"]["template"]["metadata"]["labels"]
    assert service["selector"].items() <= labels.items()
    [rule] = _one(rendered.site, "Ingress")["spec"]["rules"]
    [path] = rule["http"]["paths"]
    assert rule["host"] == DOMAIN and path["path"] == "/"
    assert path["backend"]["service"] == {
        "name": "loom", "port": {"name": service["ports"][0]["name"]}}
    assert _one(rendered.site, "Ingress")["spec"]["tls"][0]["hosts"] == [DOMAIN]


def test_no_forwarder_is_trusted_until_the_operator_names_one(rendered):
    """D17: `peer`, and FORWARDED_ALLOW_IPS never `*`. An unedited example trusts an RFC
    5737 range, which no proxy connects from."""
    base = _one(rendered.base, "ConfigMap")["data"]
    site = _one(rendered.site, "ConfigMap")["data"]
    assert base["LOOM_CLIENT_IP_SOURCE"] == site["LOOM_CLIENT_IP_SOURCE"] == "peer"
    assert base["FORWARDED_ALLOW_IPS"] == "127.0.0.1"
    assert site["FORWARDED_ALLOW_IPS"] == PLACEHOLDER_PROXIES
    assert {**base, "FORWARDED_ALLOW_IPS": PLACEHOLDER_PROXIES} == site
    policy = _one(rendered.site, "NetworkPolicy")["spec"]
    labels = _one(rendered.site, "StatefulSet")["spec"]["template"]["metadata"]["labels"]
    assert policy["podSelector"]["matchLabels"].items() <= labels.items()
    assert set(policy["policyTypes"]) == {"Ingress", "Egress"}
    assert not policy.get("egress"), "the server opens no connection of its own"
    [ingress] = policy["ingress"]
    assert [p["port"] for p in ingress["ports"]] == ["http"]
    # ONE item with both selectors is "and"; an item each would be "or".
    [peer] = ingress["from"]
    assert set(peer) == {"namespaceSelector", "podSelector"}
    assert all(selector["matchLabels"] for selector in peer.values()), peer


def test_the_puller_may_only_exec_into_the_servers_pod(rendered):
    assert _one(rendered.site, "Role")["rules"] == [
        {"apiGroups": [""], "resources": ["pods"], "resourceNames": [POD], "verbs": ["get"]},
        {"apiGroups": [""], "resources": ["pods/exec"], "resourceNames": [POD],
         "verbs": ["create", "get"]}]
    [subject] = _one(rendered.site, "RoleBinding")["subjects"]
    assert (subject["kind"], subject["name"]) == ("ServiceAccount", "loom-pull")


def test_the_examples_carry_no_real_value(rendered):
    """AGENTS.md rule 15: example values, never a real host, registry or credential."""
    [secret] = rendered.secret
    assert secret["metadata"]["name"] == "loom-secrets" and "data" not in secret
    assert set(secret["stringData"].values()) == {"replace-me"}
    hosts = re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|eu|es|cloud)\b")
    allowed = {"registry.example.com", DOMAIN, "example.com",
               "k8s.io", "networking.k8s.io", "rbac.authorization.k8s.io",
               "kustomize.config.k8s.io", "kubernetes.io", "app.kubernetes.io"}
    for path in sorted(KUBE_DIR.iterdir()):
        assert set(hosts.findall(path.read_text(encoding="utf-8"))) <= allowed, path.name


# --------------------------------------------------------------------------- #
# The live cluster                                                             #
# --------------------------------------------------------------------------- #
PRIVATE = ipaddress.ip_network("172.16.0.0/12")      # every range of this run is inside it
COMPOSE_WAVES = ipaddress.ip_network("172.16.216.0/22")  # README.md, "Subnets": r's and s's


def _used_subnets() -> list:
    used = [COMPOSE_WAVES]
    for network in _ok(_docker("network", "ls", "-q")).split():
        seen = _docker("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}} {{end}}",
                       network)
        # Another suite may have removed it since the listing: then it uses nothing.
        assert seen.returncode == 0 or "not found" in _out(seen), _out(seen)
        used += [ipaddress.ip_network(s) for s in seen.stdout.decode().split() if ":" not in s]
    return used


def _create_network(run: str):
    """The run's Docker network, on a free /24 inside 172.16.0.0/12 that this run chooses:
    what the daemon would pick depends on its settings."""
    used = _used_subnets()
    for block in reversed(list(PRIVATE.subnets(new_prefix=24))):
        if any(block.overlaps(u) for u in used):
            continue
        made = _docker("network", "create", "--label", f"{LABEL}={run}", "--subnet", str(block),
                       run)
        if made.returncode == 0:
            return block
        assert "overlap" in _out(made).lower(), _out(made)   # another suite was faster: go on
    pytest.fail(f"no free /24 inside {PRIVATE} for the throwaway cluster: {used}")


def _free_ranges() -> tuple[str, str]:
    """Pod and service ranges inside 172.16.0.0/12 that overlap no Docker network here."""
    used = _used_subnets()
    for block in PRIVATE.subnets(new_prefix=19):
        if not any(block.overlaps(u) for u in used):
            pods, services = block.subnets(new_prefix=20)
            return str(pods), str(services)
    pytest.fail(f"no free /19 inside {PRIVATE} for the throwaway cluster: {used}")


@dataclass
class Cluster:
    name: str
    site: Path
    pod_cidr: str
    ca_pem: str = ""
    https_port: str = ""
    token: str = ""
    project_id: int = 0
    clients: list[str] = field(default_factory=list)

    def run(self, name: str, *args: str) -> None:
        """`docker run -d` of a container of this run: labelled, so that it is removed."""
        _ok(_docker("run", "-d", "--name", name, "--network", self.name,
                    "--label", f"{LABEL}={self.name}", *args))

    def address(self, container: str) -> str:
        return _ok(_docker("inspect", "-f", "{{range .NetworkSettings.Networks}}"
                           "{{.IPAddress}}{{end}}", container)).strip()

    def node(self, *args: str, input: bytes | None = None,
             timeout: int = 420) -> subprocess.CompletedProcess:
        return _docker("exec", *(["-i"] if input is not None else []), self.name, *args,
                       input=input, timeout=timeout)

    def kubectl(self, *args: str, input: bytes | None = None,
                timeout: int = 420) -> subprocess.CompletedProcess:
        return self.node("kubectl", "-n", NS, *args, input=input, timeout=timeout)

    def get(self, *args: str) -> dict:
        return json.loads(_ok(self.kubectl("get", *args, "-o", "json")))

    def pod(self) -> dict:
        return self.get("pod", POD)

    def claim(self) -> str:
        return next(v["persistentVolumeClaim"]["claimName"]
                    for v in self.pod()["spec"]["volumes"] if v["name"] == "data")

    def log(self, container: str = SERVER) -> str:
        return _out(self.kubectl("logs", POD, "-c", container))

    def printed(self, commands: str, **variables: str) -> subprocess.CompletedProcess:
        """Run commands as a document prints them, in the operator's directory."""
        _ok(_docker("cp", f"{self.site}/.", f"{self.name}:/work/loom-site/"))
        env = [f"{name}={value}" for name, value in variables.items()]
        return self.node("env", *env, "sh", "-c", f"cd /work/loom-site\n{commands}")

    def apply(self) -> None:
        """`kubectl apply -k` of the operator's directory, as the guide has it."""
        _ok(self.printed("kubectl apply -k ."))

    def names(self, *what: str) -> list[str]:
        return _ok(self.kubectl("get", *what, "-o", "name")).split()

    def node_of(self, claim: str) -> str:
        """The node that has the claim's (local) volume."""
        volume = self.get("pvc", claim)["spec"]["volumeName"]
        [term] = json.loads(_ok(self.node("kubectl", "get", "pv", volume, "-o", "json")))[
            "spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"]
        [value] = term["matchExpressions"][0]["values"]
        return value

    def wait_ready(self) -> None:
        _ok(self.kubectl("wait", "--for=create", f"pod/{POD}", "--timeout=60s"))
        done = self.kubectl("wait", "--for=condition=Ready", f"pod/{POD}", "--timeout=300s")
        assert done.returncode == 0, (
            f"{_out(done)}\n{_out(self.kubectl('describe', 'pods'))[-3500:]}\n"
            f"{self.log()[-2000:]}\n{self.log(BACKUP)[-1000:]}")
        if self.clients:                # the controller learns the new pod's address
            _until(lambda: self.edge(self.clients[0], [{"path": "/api/health"}])[0].get(
                "status") == 200, "health through the ingress", 60)

    def client(self) -> tuple[str, str]:
        """A new client machine: a container on the node's network, and its address."""
        name = f"{self.name}-client-{len(self.clients)}"
        self.clients.append(name)
        self.run(name, "--add-host", f"{DOMAIN}:{self.address(self.name)}",
                 "-e", f"LOOM_CA={self.ca_pem}", "--entrypoint", "sleep",
                 f"{IMAGE_NAME}:{self.name}", "3600")
        return name, self.address(name)

    def edge(self, client: str, steps: list[dict]) -> list[dict]:
        """HTTPS requests from a client machine, through the ingress controller."""
        steps = [{**s, "url": f"https://{DOMAIN}:{self.https_port}{s['path']}"} for s in steps]
        done = _docker("exec", client, "python", "-c", CLIENT.read_text(), json.dumps(steps))
        return json.loads(_ok(done).strip().splitlines()[-1])

    def search(self, term: str) -> list[dict]:
        [found] = self.edge(self.clients[0], [{
            "path": f"/api/projects/{self.project_id}/entries?q={term}", "token": self.token}])
        assert found.get("status") == 200, found
        return found["body"]["entries"]

    def post_entry(self, marker: str) -> None:
        content = f"## Decisions\n\n- [fact] The goal-u probe entry carries {marker}.\n"
        [made] = self.edge(self.clients[0], [{
            "method": "POST", "path": "/api/entries", "token": self.token,
            "body": {"project_remote": GOAL_REMOTE, "session_id": f"u-{marker}",
                     "content_md": content,
                     "content_hash": hashlib.sha256(content.encode()).hexdigest()}}])
        assert made.get("status") == 201, made

    def volume_dir(self, claim: str) -> str:
        """Where k3s's provisioner keeps a claim's volume on the node."""
        volume = self.get("pvc", claim)["spec"]["volumeName"]
        [path] = _ok(self.node("sh", "-c",
                               f"ls -d /var/lib/rancher/k3s/storage/{volume}_*")).split()
        return path

    def fingerprint(self, claim: str) -> str:
        return _ok(self.node("sh", "-c", f"cd {self.volume_dir(claim)} && find . -type f "
                             "-exec sha256sum {} + | sort -k2 && find . -exec stat -c "
                             "'%n %a %u %s %Y' {} + | sort"))

    def restore(self, file: Path, namespace: str = NS, **shim: str
                ) -> subprocess.CompletedProcess:
        """The real restore.sh, with `SHIM` in front of the real kubectl."""
        _ok(_docker("cp", str(file), f"{self.name}:/work/{file.name}"))
        env = [f"{name}={value}" for name, value in shim.items()]
        return self.node("env", "PATH=/work/shim:/bin", *env, "sh",
                         "/work/loom/deploy/kubernetes/restore.sh", namespace,
                         f"/work/{file.name}")


# Every call goes to the real cluster. It can fail one verb, as a lost connection does, hold
# one up, cut what is sent to `exec` after some bytes, and it keeps what `create` was given.
SHIM = """#!/bin/sh
for word in "$@"; do
  if [ "$word" = "$SHIM_FAILS" ]; then echo "shim: connection refused" >&2; exit 1; fi
  if [ "$word" = "$SHIM_HOLDS" ]; then touch /work/holding; sleep 3; fi
  if [ "$word" = exec ] && [ -n "$SHIM_CUTS" ]; then
    head -c "$SHIM_CUTS" | /bin/kubectl "$@"; exit
  fi
  if [ "$word" = create ]; then tee /work/created.yaml | /bin/kubectl "$@"; exit; fi
done
exec /bin/kubectl "$@"
"""
# One second for ever, for every run: names must not depend on the clock alone.
SHIM_DATE = """#!/bin/sh
[ -z "$SHIM_STAMP" ] || { echo "$SHIM_STAMP"; exit; }
exec /bin/date "$@"
"""
# The same random bytes for every run: a clean-up must not depend on luck.
SHIM_OD = """#!/bin/sh
[ -z "$SHIM_RANDOM" ] || { echo "$SHIM_RANDOM"; exit; }
exec /bin/od "$@"
"""


def _plugin_wheel(path: Path) -> None:
    """The smallest installable server plugin (D21): one module and its entry point."""
    info = "goalplug-1.0.dist-info"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr("goalplug.py", "def register(app):\n"
                       "    app.add_api_route('/api/goalplug', lambda: {'goalplug': True})\n")
        wheel.writestr(f"{info}/METADATA",
                       "Metadata-Version: 2.1\nName: goalplug\nVersion: 1.0\n")
        wheel.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: goal-u\n"
                       "Root-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(f"{info}/entry_points.txt",
                       "[loom.server_plugins]\ngoalplug = goalplug:register\n")
        wheel.writestr(f"{info}/RECORD", "")


def _build_images(tag: str, work: Path) -> None:
    """The server image, and one derived from it as the guide describes."""
    label = f"{LABEL}={tag}"
    done = _docker("build", "-q", "--label", label, "-t", f"{IMAGE_NAME}:{tag}", str(REPO_ROOT),
                   timeout=1800)
    assert done.returncode == 0, _out(done)[-3000:]
    context = work / "derived"
    context.mkdir()
    _plugin_wheel(context / "goalplug-1.0-py3-none-any.whl")
    (context / "Dockerfile").write_text(
        f"FROM {IMAGE_NAME}:{tag}\nCOPY *.whl /tmp/\n"
        "RUN /usr/local/bin/python -m pip --python /app/.venv/bin/python install "
        "--no-cache-dir --no-index /tmp/*.whl && rm /tmp/*.whl\n", encoding="utf-8")
    done = _docker("build", "-q", "--label", label, "-t", f"{IMAGE_NAME}:{tag}-plugin",
                   str(context))
    assert done.returncode == 0, _out(done)[-3000:]
    # An operator's machine: the two shells the guide names, and the cluster's own kubectl.
    (context / "Dockerfile").write_text(
        f"FROM {K3S_IMAGE} AS k3s\nFROM {IMAGE_NAME}:{tag}\n"
        "COPY --from=k3s /bin/k3s /usr/local/bin/kubectl\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends zsh\n",
        encoding="utf-8")
    done = _docker("build", "-q", "--label", label, "-t", f"{IMAGE_NAME}:{tag}-operator",
                   str(context))
    assert done.returncode == 0, _out(done)[-3000:]


NODE = ("--privileged", "--tmpfs", "/run", "--tmpfs", "/var/run")


@pytest.fixture(scope="session")
def cluster(tmp_path_factory):
    _require_docker()
    name = f"loom-goal-u-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    work = tmp_path_factory.mktemp("goal-u")
    site = _operator_dir(work)
    live = Cluster(name, site, "")
    with reaped(name):
        _create_network(name)
        live.pod_cidr, services = _free_ranges()
        dns = str(ipaddress.ip_network(services)[10])
        live.run(name, *NODE, "--hostname", "node-a", "-e", f"K3S_TOKEN={name}", K3S_IMAGE,
                 "server", "--cluster-cidr", live.pod_cidr, "--service-cidr", services,
                 "--cluster-dns", dns, "--disable", "servicelb,metrics-server")
        _build_images(name, work)       # while the node starts
        _start(live, work)
        yield live


@pytest.fixture(scope="session")
def two_nodes(cluster) -> Cluster:
    """The cluster with a second, emptier node, which the scheduler prefers for any pod that
    is free to go there: `node-a` is given a pod that asks for most of its CPU."""
    second = f"{cluster.name}-b"
    cluster.run(second, *NODE, "--hostname", "node-b", "-e", f"K3S_TOKEN={cluster.name}",
                "-e", f"K3S_URL=https://{cluster.name}:6443", K3S_IMAGE, "agent")
    _import_images(second, cluster.site.parent / "images.tar")
    _until(lambda: _out(cluster.node("kubectl", "get", "nodes")).count(" Ready") == 2,
           "the second node")
    cpus = int(json.loads(_ok(cluster.node("kubectl", "get", "node", "node-a", "-o", "json")))[
        "status"]["allocatable"]["cpu"])
    ballast = {"apiVersion": "v1", "kind": "Pod",
               "metadata": {"name": "ballast", "namespace": "default"},
               "spec": {"nodeName": "node-a", "terminationGracePeriodSeconds": 0, "containers": [{
                   "name": "idle", "image": f"{IMAGE_NAME}:{cluster.name}",
                   "command": ["sleep", "36000"],
                   "resources": {"requests": {"cpu": f"{cpus * 700}m"}}}]}}
    _ok(cluster.node("kubectl", "apply", "-f", "-", input=json.dumps(ballast).encode()))
    return cluster


def _until(check, what: str, timeout: float = 240):
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(1)
    return value


def _import_images(node: str, archive: Path) -> None:
    ctr = ("docker", "exec", node, "ctr", "-n", "k8s.io")
    _until(lambda: subprocess.run([*ctr, "version"], capture_output=True).returncode == 0,
           f"containerd on {node}")
    _ok(_docker("exec", node, "mkdir", "-p", "/work/shim"))
    _ok(_docker("cp", str(archive), f"{node}:/work/images.tar"))
    _ok(_docker(*ctr[1:], "images", "import", "/work/images.tar"))


# What an operator may add to their overlay before the first start (guide §3 and §4): another
# class and size for the database, and scheduling rules. None of them limits this cluster.
OPERATOR_PATCHES = f"""
  - patch: |-
      apiVersion: v1
      kind: PersistentVolumeClaim
      metadata:
        name: loom-data
      spec:
        storageClassName: "{DATA_CLASS}"
        resources: {{requests: {{storage: {DATA_SIZE}}}}}
  - patch: |-
      apiVersion: apps/v1
      kind: StatefulSet
      metadata:
        name: loom
      spec:
        template:
          spec:
            imagePullSecrets: [{{name: goal-registry}}]
            nodeSelector: {{kubernetes.io/os: linux}}
            tolerations: [{{key: goal, operator: Exists, effect: NoSchedule}}]
            affinity:
              nodeAffinity:
                preferredDuringSchedulingIgnoredDuringExecution:
                  - weight: 1
                    preference:
                      matchExpressions: [{{key: goal, operator: Exists}}]
"""


def _start(live: Cluster, work: Path) -> None:
    """Install Loom by the guide: images, namespace, certificate, the edited examples."""
    _until(lambda: b" Ready" in live.node("kubectl", "get", "nodes").stdout, "the node")
    archive = work / "images.tar"
    _ok(_docker("save", "-o", str(archive), f"{IMAGE_NAME}:{live.name}",
                f"{IMAGE_NAME}:{live.name}-plugin"))
    _import_images(live.name, archive)
    for name, text in (("kubectl", SHIM), ("date", SHIM_DATE), ("od", SHIM_OD)):
        _ok(live.node("sh", "-c", f"cat > /work/shim/{name} && chmod +x /work/shim/{name}",
                      input=text.encode()))
    _ok(live.node("kubectl", "apply", "-f", "-", input=json.dumps({
        "apiVersion": "storage.k8s.io/v1", "kind": "StorageClass",
        "metadata": {"name": DATA_CLASS}, "provisioner": "rancher.io/local-path",
        "volumeBindingMode": "WaitForFirstConsumer"}).encode()))

    cert = _ok(_docker(
        "run", "--rm", "--network", "none", "--entrypoint", "sh", f"{IMAGE_NAME}:{live.name}",
        "-c", "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout /tmp/k -out /tmp/c "
        f"-subj /CN={DOMAIN} -addext subjectAltName=DNS:{DOMAIN} 2>/dev/null; cat /tmp/c /tmp/k"))
    live.ca_pem = cert[:cert.index("-----BEGIN PRIVATE KEY")]
    (work / "tls.pem").write_text(cert, encoding="utf-8")

    _ok(live.node("kubectl", "create", "namespace", NS))
    _ok(live.node("kubectl", "label", "namespace", NS,
                  "pod-security.kubernetes.io/enforce=restricted"))
    _ok(_docker("cp", str(work / "tls.pem"), f"{live.name}:/work/tls.pem"))
    _ok(live.kubectl("create", "secret", "tls", "loom-tls", "--cert=/work/tls.pem",
                     "--key=/work/tls.pem"))

    # Exactly the edits the guide lists.
    _replace(live.site / "kustomization.yaml",
             ('newTag: "0.1.0"', f"newTag: {live.name}"),
             (f"FORWARDED_ALLOW_IPS: {PLACEHOLDER_PROXIES}",
              f"FORWARDED_ALLOW_IPS: {live.pod_cidr}"))
    with (live.site / "kustomization.yaml").open("a", encoding="utf-8") as overlay:
        overlay.write(OPERATOR_PATCHES)
    _replace(live.site / "ingress.yaml",
             ("ingressClassName: your-ingress-class", "ingressClassName: traefik"))
    _replace(live.site / "networkpolicy.yaml",
             ("kubernetes.io/metadata.name: your-ingress-namespace",
              f"kubernetes.io/metadata.name: {CONTROLLER_NS}"),
             ("app.kubernetes.io/name: your-ingress-controller",
              f"app.kubernetes.io/name: {CONTROLLER}"))
    _ok(_docker("cp", str(live.site.parent / "loom"), f"{live.name}:/work/loom"))
    _ok(live.node("mkdir", "-p", "/work/loom-site"))
    live.apply()
    live.wait_ready()

    # The controller must see each client's own address (the guide's requirement).
    traefik = ("-n", "kube-system", "svc", "traefik")
    _until(lambda: live.node("kubectl", "get", *traefik).returncode == 0, "Traefik's Service")
    _ok(live.node("kubectl", "patch", *traefik, "-p",
                  '{"spec":{"externalTrafficPolicy":"Local"}}'))
    live.https_port = _ok(live.node(
        "kubectl", "get", *traefik, "-o",
        'jsonpath={.spec.ports[?(@.name=="websecure")].nodePort}')).strip()

    made = _ok(live.kubectl("exec", POD, "-c", SERVER, "--", "python", "-m", "server.admin",
                            "adduser", "--name", "goal-u", "--email", "goal-u@example.invalid"))
    live.token = kit.parse_admin_token(made)
    client, _ = live.client()
    live.wait_ready()
    [registered] = live.edge(client, [{"method": "POST", "path": "/api/projects",
                                       "token": live.token, "body": {"remote_url": GOAL_REMOTE}}])
    assert registered.get("status") == 201, registered
    live.project_id = registered["body"]["id"]
    live.post_entry(FIRST)


def _audit_ips(log: str) -> list[str]:
    return re.findall(r"auth outcome=\S+ timestamp=\S+ client_ip=(\S+)", log)




def _pull(live: Cluster, dest: Path) -> dict[str, tarfile.TarInfo]:
    """The export the documented pull uses, with the puller's own token and nothing else."""
    token = _ok(live.kubectl("create", "token", "loom-pull")).strip()
    done = live.node("kubectl", "--kubeconfig=/dev/null", "--server=https://127.0.0.1:6443",
                     "--certificate-authority=/var/lib/rancher/k3s/server/tls/server-ca.crt",
                     f"--token={token}", "-n", NS, "exec", POD, "-c", BACKUP, "--",
                     BACKUP_SH, "--export")
    assert done.returncode == 0, _out(done)[-2000:]
    members = {}
    with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as tar:
        for member in tar.getmembers():
            members[member.name] = member
            (dest / member.name).write_bytes(tar.extractfile(member).read())
    return members


def _back_up_now(live: Cluster) -> str:
    """A backup by hand, as the runbook has it; its file name."""
    made = _ok(live.kubectl("exec", POD, "-c", BACKUP, "--", BACKUP_SH))
    name = re.search(r"wrote /backups/loom/(loom-\S+\.db) .*integrity_check ok", made)
    assert name and BACKUP_NAME.fullmatch(name.group(1)), made
    return name.group(1)


def _entries_with(database: Path, marker: str) -> int:
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        [count] = conn.execute("SELECT count(*) FROM entries WHERE content_md LIKE ?",
                               (f"%{marker}%",)).fetchone()
        return count
    finally:
        conn.close()


@dataclass
class Pulled:
    name: str
    file: Path
    member: tarfile.TarInfo


@pytest.fixture(scope="session")
def backup(cluster, tmp_path_factory) -> Pulled:
    """A backup of the live server, taken by hand and pulled out of the cluster."""
    name = _back_up_now(cluster)
    dest = tmp_path_factory.mktemp("goal-u-pulled")
    # By name: the backup container's own loop may add a newer one at any moment.
    member = _pull(cluster, dest)[name]
    return Pulled(name, dest / name, member)


# --------------------------------------------------------------------------- #
# The server behind the controller                                             #
# --------------------------------------------------------------------------- #
def test_the_server_answers_through_the_ingress(cluster):
    [health] = cluster.edge(cluster.clients[0], [{"path": "/api/health"}])
    assert health == {"status": 200, "body": {"status": "ok", "version": "0.1.0"}}
    assert [FIRST in e["content_md"] for e in cluster.search(FIRST)] == [True]
    log = cluster.log()
    assert "client_ip_source mode=peer" in log and "server_plugins names=none" in log
    assert "WARNING" not in log, log[-2000:]


def test_the_running_containers_are_app_on_a_read_only_root(cluster):
    script = ("import os; print(os.getuid(), os.getgid()); "
              "print(os.path.exists('/var/run/secrets/kubernetes.io'))\n"
              "for p in ('/app/x', '/etc/x', '/data/.probe', '/tmp/.probe'):\n"
              "    try: open(p, 'w').close(); os.remove(p); print('w')\n"
              "    except OSError: print('ro')")
    for container in (SERVER, BACKUP):
        done = cluster.kubectl("exec", POD, "-c", container, "--",
                               CONFIG["LOOM_SERVER_PY"], "-c", script)
        assert _ok(done).split() == [str(APP_ID), str(APP_ID), "False", "ro", "ro", "w", "w"]


def test_a_postgresql_url_beside_the_manifests_path_stops_the_server_and_the_backup(
        cluster, rendered):
    """D28 on this topology: the image names no database, so the ConfigMap's `LOOM_DB` is what
    selects SQLite. With a URL as well, neither container guesses which one is meant."""
    settings = _one(rendered.site, "ConfigMap")["data"]
    assert {n for n in settings if re.match("LOOM_(DB|DATABASE)", n)} == {"LOOM_DB"}
    url = "postgresql://goaluser:goalsecret@db.example.com/goaldb"
    env = [f"--env={name}={value}" for name, value in settings.items()]
    for command, status, says in (((), 78, "docker-entrypoint: "),
                                  ((BACKUP_SH,), 1, "backup.sh: ")):
        done = _docker("run", "--rm", "--network", "none", "--user", str(APP_ID), *env,
                       f"--env=LOOM_DATABASE_URL={url}",
                       *(["--entrypoint", command[0]] if command else []),
                       f"{IMAGE_NAME}:{cluster.name}")
        out = _out(done)
        assert done.returncode == status and says in out and "LOOM_DATABASE_URL" in out, out
        assert not re.search("goaluser|goalsecret|db.example|goaldb", out), out
    guide = re.sub(r"\s+", " ", docs.kubernetes_guide())
    assert "These files run the server on SQLite only" in guide
    assert "`LOOM_DATABASE_URL`" in guide and "`docs/DATABASE.md`" in guide


def test_each_client_is_keyed_by_its_own_address_and_cannot_forge_it(cluster):
    forger, forger_ip = cluster.client()
    other, other_ip = cluster.client()
    bad = [{"path": "/api/projects", "token": "always-invalid",
            "headers": {"X-Forwarded-For": f"192.0.2.{n}", "X-Real-Ip": f"203.0.113.{n}",
                        "Fly-Client-IP": f"198.51.100.{n}"}}
           for n in range(1, AUTH_FAILURE_LIMIT + 2)]
    assert [r.get("status") for r in cluster.edge(forger, bad)] == (
        [401] * AUTH_FAILURE_LIMIT + [429])
    assert [r.get("status") for r in cluster.edge(other, bad[:1])] == [401]
    ips = _audit_ips(cluster.log())
    assert ips.count(forger_ip) == AUTH_FAILURE_LIMIT + 1 and ips.count(other_ip) == 1, ips
    assert set(ips) == {forger_ip, other_ip}, "a proxy's or a forged address reached the log"
    [valid] = cluster.edge(forger, [{"path": "/api/projects", "token": cluster.token}])
    assert valid.get("status") == 200, "a valid token is never rate-limited (D17)"


def test_a_header_that_was_appended_to_is_right_only_for_a_client_outside_the_list(cluster):
    """What the guide and D24 say of a controller that appends. The request comes from the
    pod's own address, which is in the trusted range as a controller's is; the last address
    is the one an appending controller would add for the client it sees."""
    pod_ip = cluster.pod()["status"]["podIP"]
    inside = str(ipaddress.ip_network(cluster.pod_cidr)[4000])
    steps = [{"url": f"http://{pod_ip}:8080/api/projects", "token": "always-invalid",
              "headers": {"X-Forwarded-For": f"203.0.113.66, {seen}"}}
             for seen in ("198.51.100.7", inside)]
    before = len(_audit_ips(cluster.log()))
    _ok(cluster.kubectl("exec", POD, "-c", SERVER, "--", "python", "-c", CLIENT.read_text(),
                        json.dumps(steps)))
    assert _audit_ips(cluster.log())[before:] == ["198.51.100.7", "203.0.113.66"]
    assert "correct only for clients whose own address is outside the list" in re.sub(
        r"\s+", " ", docs.kubernetes_guide())


def test_a_client_cannot_use_up_the_allowance_of_the_probes(cluster):
    """A client whose address a load balancer replaced arrives with the node's, which is also
    where the kubelet's own `httpGet` would come from. Here the node itself is that client."""
    pod = cluster.pod()
    flood = _ok(cluster.node("sh", "-c", (
        "end=$(($(date +%s) + 14)); while [ $(date +%s) -lt $end ]; do "
        f"wget -qO /dev/null http://{pod['status']['podIP']}:8080/api/health 2>&1; done; true")))
    assert flood.count("429") > HEALTH_LIMIT_PER_MIN, "the flood must have filled its window"
    log = cluster.log()
    log = log[log.index('"GET /api/health HTTP/1.1" 429'):]      # from when it was full
    probes = re.findall(r'127\.0\.0\.1:\d+ - "GET /api/health HTTP/1\.1" (\d+)', log)
    assert probes and set(probes) == {"200"}, probes[-5:]
    events = _ok(cluster.kubectl("get", "events", "--field-selector", "reason=Unhealthy", "-o",
                                 "jsonpath={.items[*].message}"))
    assert "429" not in events, events
    after = cluster.pod()
    assert after["metadata"]["uid"] == pod["metadata"]["uid"]
    assert all(s["ready"] for s in after["status"]["containerStatuses"])


def _policy_check(live: Cluster, namespace: str) -> str:
    """The check the guide prints; its one-word answer."""
    printed = docs.block(docs.kubernetes_guide(), "kubectl -n default run loom-probe")
    done = live.printed(printed.replace("kubectl -n default ", f"kubectl -n {namespace} "))
    # kubectl prints the output of a pod that ends at once from the attach AND from the log.
    answers = set(re.findall(r"^(OPEN|BLOCKED|NO RESULT): ", _out(done), re.M))
    assert len(answers) <= 1, f"the check contradicts itself: {_out(done)}"
    return answers.pop() if answers else _out(done)


def test_only_the_controllers_pods_reach_the_server_and_the_printed_check_shows_it(cluster):
    """The live half of FORWARDED_ALLOW_IPS: the pod range is trusted, so a pod that can
    connect can name its own address. `kube-system` is the controller's own namespace here."""
    steps = [{"url": f"http://{host}/api/health", "timeout": 4} for host in
             (f"{cluster.pod()['status']['podIP']}:8080", f"loom.{NS}.svc.cluster.local")]
    for namespace in ("default", CONTROLLER_NS):
        done = cluster.node(
            "kubectl", "-n", namespace, "run", "intruder", "--rm", "-i", "--quiet",
            "--restart=Never", f"--image={IMAGE_NAME}:{cluster.name}", "--command", "--",
            "python", "-c", CLIENT.read_text(), json.dumps(steps))
        results = json.loads(_ok(done).strip().splitlines()[-1])
        assert len(results) == 2 and all("error" in r for r in results), (namespace, results)
        assert _policy_check(cluster, namespace) == "BLOCKED", namespace

    _ok(cluster.kubectl("delete", "networkpolicy", "loom"))
    try:
        _until(lambda: _policy_check(cluster, "default") == "OPEN",
               "the check to see that there is no policy", 60)
    finally:
        cluster.apply()
    _until(lambda: _policy_check(cluster, "default") == "BLOCKED", "the policy to be back", 60)


# --------------------------------------------------------------------------- #
# Backups and the pull                                                         #
# --------------------------------------------------------------------------- #
def test_a_backup_is_verified_private_and_pulled_out_of_the_cluster(cluster, backup):
    assert backup.member.mode & 0o777 == 0o600
    modes = _ok(cluster.kubectl("exec", POD, "-c", BACKUP, "--", "stat", "-c", "%a %U",
                                "/backups/loom"))
    mode, owner = modes.split()
    # `fsGroup` adds the setgid bit to what a volume holds; the permissions are the last three.
    assert (mode[-3:], owner) == ("700", "app"), modes
    assert _entries_with(backup.file, FIRST) == 1


def test_the_puller_can_exec_into_the_pod_and_do_nothing_else(cluster):
    for verb, what in (("get", "secrets"), ("delete", f"pod/{POD}"), ("create", "pods"),
                       ("list", "pods"), ("create", "pods/other")):
        denied = cluster.kubectl("auth", "can-i", verb, what, "--as", PULLER,
                                 *(["--subresource=exec"] if what == "pods/other" else []))
        assert denied.stdout.decode().strip() == "no", (verb, what, _out(denied))
    # What the files must therefore say: the WHOLE pod, so the server's environment as well.
    seen = _ok(cluster.kubectl("--as", PULLER, "exec", POD, "-c", SERVER, "--", "env"))
    assert f"LOOM_DB={DB_PATH}" in seen
    for text in (docs.kubernetes_guide(),
                 (KUBE_DIR / "backup-puller.example.yaml").read_text(encoding="utf-8")):
        assert "environment" in text and "loom-secrets" in text and "delete the backups" in (
            re.sub(r"\s+#? ?", " ", text))


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_the_printed_pull_works_in_both_shells_and_from_cron(cluster, backup, shell):
    """The operator's kubeconfig names its CA as a FILE here, which `--raw` alone leaves out."""
    guide = docs.kubernetes_guide()
    setup = docs.block(guide, "set-credentials loom-pull")
    assert "#" not in setup, "an interactive zsh does not take comments"
    machine = f"{cluster.name}-{shell}"
    cluster.run(machine, "--entrypoint", "sleep", f"{IMAGE_NAME}:{cluster.name}-operator", "3600")

    def on(*args: str, input: str | None = None) -> subprocess.CompletedProcess:
        return _docker("exec", "-i", "-w", "/root", machine, *args,
                       input=(input or "").encode())

    config = _ok(cluster.node("cat", "/etc/rancher/k3s/k3s.yaml"))
    [authority] = re.findall(r"certificate-authority-data: (\S+)", config)
    _ok(on("sh", "-c", "base64 -d > /root/cluster-ca.crt", input=authority))
    config = config.replace("127.0.0.1", cluster.address(cluster.name)).replace(
        f"certificate-authority-data: {authority}", "certificate-authority: /root/cluster-ca.crt")
    _ok(on("sh", "-c", "mkdir -p .kube bin && cat > .kube/config", input=config))
    _ok(on(shell, "-c", setup))
    _ok(on("sh", "-c", "cmp ca.pem cluster-ca.crt && rm .kube/config ca.pem"))

    _ok(_docker("cp", str(KUBE_DIR / "pull.sh"), f"{machine}:/root/pull.sh"))   # its `scp`
    _ok(on(shell, "-c", docs.block(guide, "chmod +x")))
    _ok(on("sh", "-c", "rm -r loom-offsite"))
    fields = docs.block(guide, "$HOME/bin/loom-pull\n").split(None, 5)

    def cron(settings: str = "") -> subprocess.CompletedProcess:
        return on("env", "-i", "HOME=/root", "SHELL=/bin/sh", "PATH=/usr/bin:/bin", "/bin/sh",
                  "-c", settings + fields[5].strip())

    done = cron()
    assert done.returncode == 0, _out(done)
    assert _ok(on("sha256sum", f"loom-offsite/{backup.name}")).split()[0] == (
        hashlib.sha256(backup.file.read_bytes()).hexdigest())
    # How the guide has the operator see the alert once.
    assert "`LOOM_PULL_MAX_AGE_H=0` in front of the command" in guide
    alert = cron("LOOM_PULL_MAX_AGE_H=0 ")
    assert alert.returncode != 0 and "NO NEW BACKUP" in _out(alert), _out(alert)


def _compose_pull() -> str:
    part = docs.section(docs.GUIDE, "### 8a. The off-host copy", "### 8b.")
    return docs.block(part, "#!/usr/bin/env bash")


@pytest.mark.parametrize("script", [(KUBE_DIR / "pull.sh").read_text, _compose_pull],
                         ids=["kubernetes", "compose"])
def test_a_full_destination_never_keeps_part_of_a_copy_under_its_name(cluster, script):
    """GNU `mv` from another file system leaves what it wrote before the disk was full. The next
    pull saw the name, kept the file and exited 0."""
    run = textwrap.dedent("""\
        import os, sqlite3, subprocess, sys, time
        os.makedirs("/tmp/server"), os.makedirs("/tmp/bin")
        for hours in (6, 0):
            at = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - hours * 3600))
            db = sqlite3.connect(f"/tmp/server/loom-{at}.000000Z.db")
            db.execute("CREATE TABLE t (x)")
            db.execute("INSERT INTO t VALUES (zeroblob(1500000))")
            db.commit()
        def tool(name, text):
            with open(f"/tmp/bin/{name}", "w") as f:
                f.write("#!/bin/sh\\n" + text)
            os.chmod(f"/tmp/bin/{name}", 0o755)
        tool("kubectl", 'shift 7; export LOOM_BACKUP_DIR=/tmp/server; exec "$@"')
        tool("ssh", "cd /tmp/server && exec tar -cf - $(ls)")
        dest = "/root/loom-offsite/"
        def pull():
            env = {**os.environ, "PATH": "/tmp/bin:" + os.environ["PATH"]}
            code = subprocess.run(["bash", "-c", sys.argv[1]], env=env).returncode
            here = [n for n in os.listdir(dest) if n.startswith("loom-")]
            whole = [open(dest + n, "rb").read() == open("/tmp/server/" + n, "rb").read()
                     for n in here]
            print("exit", code, "whole", whole, flush=True)
        with open(dest + "ballast", "wb") as f:
            f.write(bytes(1000000))
        pull()
        os.remove(dest + "ballast")
        os.remove("/tmp/server/" + min(os.listdir("/tmp/server")))
        pull()
        """)
    done = _docker("run", "--rm", "--network", "none", "--user", "0", "--tmpfs",
                   "/root/loom-offsite:size=3500k", "--entrypoint", "python",
                   f"{IMAGE_NAME}:{cluster.name}", "-c", run, script())
    first, second = re.findall(r"^exit (\d+) whole \[(.*)\]$", _ok(done), re.M)
    assert first[0] != "0" and "False" not in first[1], _out(done)
    assert second[0] == "0" and "True" in second[1] and "False" not in second[1], _out(done)


@pytest.mark.parametrize("disk", ["1m", "12m"], ids=["few-copies", "many-copies"])
def test_a_full_backups_volume_is_freed_by_the_printed_command_only(cluster, disk):
    """In a container of the server's image, with a disk that has room for a few copies, or for
    more than the retention keeps."""
    printed = docs.block(docs.kubernetes_runbook(), "--free-half")
    [command] = re.findall(r"^kubectl -n loom exec loom-0 -c backup -- (.*)$", printed, re.M)
    script = f"""
        python -m server.admin listusers > /dev/null
        i=100
        while cp /tmp/loom.db /backups/loom/loom-20200101T000000.000$i"Z.db" 2>/dev/null
        do i=$((i+1)); done
        rm /backups/loom/loom-20200101T000000.000$i"Z.db"
        ls /backups/loom | wc -l
        LOOM_BACKUP_KEEP=1 {BACKUP_SH} && echo UNEXPECTED
        {command} > /dev/null
        ls /backups/loom | wc -l
        ls /backups/loom | tail -1
        echo "last planted: $((i-1))"
        {BACKUP_SH}"""
    done = _docker("run", "--rm", "--network", "none", "--user", str(APP_ID), "--tmpfs",
                   f"/backups/loom:size={disk},uid={APP_ID},mode=700", "-e", "LOOM_DB=/tmp/loom.db",
                   "-e", "LOOM_BACKUP_DIR=/backups/loom", "-e",
                   f"LOOM_SERVER_PY={CONFIG['LOOM_SERVER_PY']}", "--entrypoint", "sh",
                   f"{IMAGE_NAME}:{cluster.name}", "-c", script)
    out = _out(done)
    assert "UNEXPECTED" not in out and "disk is full" in out, out
    planted, left, newest = done.stdout.decode().split()[:3]
    planted, last = int(planted), int(re.search(r"last planted: (\d+)", out).group(1))
    assert (2 <= planted < 28) if disk == "1m" else planted > 28, planted
    assert int(left) == planted - planted // 2
    assert newest == f"loom-20200101T000000.000{last}Z.db", "the newest must stay"
    assert done.returncode == 0 and "integrity_check ok" in out, out


# --------------------------------------------------------------------------- #
# The upgrade                                                                  #
# --------------------------------------------------------------------------- #
def _upgrade_commands() -> str:
    return docs.block(docs.kubernetes_guide(), "backup.sh --hold")


def _backups_blocked(live: Cluster) -> tuple[str, str]:
    """Commands that make every backup fail (a file where the directory goes), and undo it."""
    volume = live.volume_dir(BACKUPS_CLAIM)
    return (f"mv {volume}/loom {volume}/aside && touch {volume}/loom",
            f"rm {volume}/loom && mv {volume}/aside {volume}/loom")


def test_a_backup_that_fails_stops_the_upgrade_before_the_cluster_knows_of_it(cluster):
    uid, applied = cluster.pod()["metadata"]["uid"], cluster.get("statefulset", "loom")
    config = (cluster.site / "kustomization.yaml").read_text(encoding="utf-8")
    block, undo = _backups_blocked(cluster)
    _replace(cluster.site / "kustomization.yaml",
             (f"newTag: {cluster.name}", f"newTag: {cluster.name}-plugin"))
    _ok(cluster.node("sh", "-c", block))
    try:
        done = cluster.printed(_upgrade_commands())
    finally:
        _ok(cluster.node("sh", "-c", undo))
        (cluster.site / "kustomization.yaml").write_text(config, encoding="utf-8")
    assert done.returncode != 0, _out(done)
    assert cluster.pod()["metadata"]["uid"] == uid
    # Not even applied: an eviction now would still start the old version.
    assert cluster.get("statefulset", "loom")["spec"] == applied["spec"]


def test_the_printed_upgrade_backs_up_first_and_never_runs_two_pods(cluster):
    # The first start may look before there is a database, and then waits for its retry.
    _until(lambda: _log_times(cluster, "integrity_check ok"), "the loop's own first backup",
           RETRY_S + 30)
    before = cluster.pod()["metadata"]["uid"]
    _replace(cluster.site / "kustomization.yaml",
             (f"newTag: {cluster.name}", f"newTag: {cluster.name}-plugin"))

    pipe = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
    kubectl = ["docker", "exec", cluster.name, "kubectl", "-n", NS]
    events = subprocess.Popen(
        [*kubectl, "get", "pods", "-l", "app.kubernetes.io/name=loom", "--watch",
         "--output-watch-events", "-o", r'jsonpath={.type} {.object.metadata.uid}{"\n"}'], **pipe)
    logs = {c: subprocess.Popen([*kubectl, "logs", "-f", "--tail=5", POD, "-c", c], **pipe)
            for c in (SERVER, BACKUP)}
    try:
        # The watch first says what there is: from then on it misses nothing.
        first_seen = events.stdout.readline().decode()
        assert first_seen.split() == ["ADDED", before], first_seen
        done = cluster.printed(_upgrade_commands())
        assert done.returncode == 0, _out(done)
        cluster.wait_ready()
        last = {c: p.communicate(timeout=30)[0].decode() for c, p in logs.items()}
    finally:
        for process in (events, *logs.values()):
            process.kill()
    out = _out(done)
    assert -1 < out.find("backup.sh: wrote") < out.find("statefulset.apps/loom configured"), out
    seen = [line.split() for line in
            (first_seen + events.communicate()[0].decode()).splitlines()]
    after = cluster.pod()["metadata"]["uid"]
    assert after != before and {uid for _, uid in seen} == {before, after}, (
        f"exactly one new pod: {seen}")
    first_new = next(i for i, (_, uid) in enumerate(seen) if uid == after)
    assert ["DELETED", before] in seen[:first_new], (
        f"the new pod must not exist before the old one is gone: {seen}")
    assert "Application shutdown complete" in last[SERVER], "SIGKILLed, not drained"
    assert "backup.sh: stopping" in last[BACKUP], last[BACKUP]

    assert "server_plugins names=goalplug" in cluster.log()
    plugin, anonymous = cluster.edge(cluster.clients[0], [
        {"path": "/api/goalplug", "token": cluster.token}, {"path": "/api/goalplug"}])
    assert plugin == {"status": 200, "body": {"goalplug": True}}
    assert anonymous.get("status") == 401, "a plugin's route passes the same gate (D21)"
    assert len(cluster.search(FIRST)) == 1, "the data must survive the upgrade"

    # The copy to go back to outlives the new version's own backups, whatever KEEP is.
    [held] = re.findall(r"wrote /backups/loom/(loom-\S+\.db) ", out)
    _ok(cluster.kubectl("exec", POD, "-c", BACKUP, "--", "env", "LOOM_BACKUP_KEEP=1", BACKUP_SH))
    left = _ok(cluster.kubectl("exec", POD, "-c", BACKUP, "--", "ls", "/backups/loom")).split()
    assert held in left and len([n for n in left if BACKUP_NAME.fullmatch(n)]) == 2, left


def test_the_rollback_warns_before_it_prints_the_old_image():
    """An older server on a migrated database is unsupported: whoever pastes the first block of
    the section must have read that."""
    rollback = " ".join(docs.kubernetes_runbook().split("**Rollback.**", 1)[1].split())
    warning, held = rollback.index("is not supported"), rollback.index("held copy")
    assert warning < held < rollback.index("```")


def test_apply_alone_does_not_restart_the_server(cluster):
    before = cluster.pod()["metadata"]["uid"]
    kustomization = cluster.site / "kustomization.yaml"
    text = kustomization.read_text(encoding="utf-8")
    kustomization.write_text(text.replace("weight: 1\n", "weight: 2\n"), encoding="utf-8")
    try:
        assert "statefulset.apps/loom configured" in _ok(cluster.printed("kubectl apply -k ."))
        time.sleep(5)
        assert cluster.pod()["metadata"]["uid"] == before
    finally:
        kustomization.write_text(text, encoding="utf-8")
        cluster.apply()


def _log_times(live: Cluster, needle: str) -> list[float]:
    lines = _out(live.kubectl("logs", POD, "-c", BACKUP, "--timestamps")).splitlines()
    return [datetime.fromisoformat(line.split()[0][:19] + "+00:00").timestamp()
            for line in lines if needle in line]


def test_a_failing_backup_is_retried_after_60_s_and_leaves_the_server_in_service(cluster):
    """No sleep is cut short: the operator sets an interval of 5 s, the guide's way, and the
    delay after a failure is read from the timestamps of the container's own log."""
    proxies = f"FORWARDED_ALLOW_IPS: {cluster.pod_cidr}\n"
    _replace(cluster.site / "kustomization.yaml",
             (proxies, f"{proxies}        LOOM_BACKUP_INTERVAL: 5s\n"))
    cluster.apply()
    _ok(cluster.kubectl("delete", "pod", POD))
    cluster.wait_ready()
    good, failed = "integrity_check ok", "BACKUP FAILED, the next try is in 60 s"
    _until(lambda: _log_times(cluster, good), "a first good backup", RETRY_S + 30)
    failures = len(_log_times(cluster, failed))
    block, undo = _backups_blocked(cluster)
    _ok(cluster.node("sh", "-c", block))
    try:
        _until(lambda: len(_log_times(cluster, failed)) > failures, "a failed backup", 30)
        assert "backup.sh: backup failed (exit 1)" in cluster.log(BACKUP)
        time.sleep(5)                   # long enough for an ingress to drop an endpoint
        [health] = cluster.edge(cluster.clients[0], [{"path": "/api/health"}])
        assert health.get("status") == 200, health
        statuses = cluster.pod()["status"]["containerStatuses"]
        assert [(s["ready"], s["restartCount"]) for s in statuses] == [(True, 0)] * 2, statuses
    finally:
        _ok(cluster.node("sh", "-c", undo))
    at = _log_times(cluster, failed)[-1]
    _until(lambda: _log_times(cluster, good)[-1] > at, "a good backup after the repair",
           RETRY_S + 30)
    retried = next(t for t in _log_times(cluster, good) if t > at)
    assert RETRY_S - 1 <= retried - at <= RETRY_S + 10, retried - at
    _replace(cluster.site / "kustomization.yaml", ("        LOOM_BACKUP_INTERVAL: 5s\n", ""))


# --------------------------------------------------------------------------- #
# restore.sh                                                                   #
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="session")
def cut(backup) -> Path:
    data = backup.file.read_bytes()
    path = backup.file.with_name("cut.db")
    path.write_bytes(data[: len(data) // 2])
    return path


def _restored(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 0, _out(done)
    return re.search(rf"({RESTORED_CLAIM.pattern}) is ready", _out(done)).group(1)


@pytest.mark.parametrize("bad", ["file", "transfer"])
def test_a_restore_refuses_a_bad_copy_and_changes_nothing(cluster, backup, cut, bad):
    pod, claims = cluster.pod()["metadata"]["uid"], cluster.names("pvc")
    if bad == "file":
        done, why = cluster.restore(cut), "integrity_check"
    else:                               # `kubectl exec` ends early, and with exit 0
        done = cluster.restore(backup.file, SHIM_CUTS="20000")
        why = f"only 20000 of {backup.file.stat().st_size} bytes arrived"
    assert done.returncode != 0, _out(done)
    assert why in _out(done) and "nothing was changed" in _out(done), _out(done)
    assert "nothing is left of" in _out(done), _out(done)
    assert f"{POD} still uses {DATA_CLAIM}" in _out(done), _out(done)
    assert cluster.names("pvc") == claims and cluster.names("pods") == [f"pod/{POD}"]
    assert cluster.pod()["metadata"]["uid"] == pod


def test_a_restore_that_cannot_clean_up_says_so_and_how(cluster, cut):
    claims = cluster.names("pvc")
    out = _out(done := cluster.restore(cut, SHIM_FAILS="delete"))
    left = set(cluster.names("pvc")) - set(claims)
    assert done.returncode != 0 and len(left) == 1, out
    assert "CLEANUP FAILED" in out and "nothing is left" not in out, out
    assert left.pop().removeprefix("persistentvolumeclaim/") in out
    [command] = re.findall(rf"^restore\.sh: +(kubectl -n {NS} delete .*)$", out, re.M)
    _ok(cluster.node(*shlex.split(command)))
    assert cluster.names("pvc") == claims and cluster.names("pods") == [f"pod/{POD}"]


def test_a_restore_that_is_interrupted_removes_what_it_made(cluster, backup):
    claims = cluster.names("pvc")
    _ok(_docker("cp", str(backup.file), f"{cluster.name}:/work/interrupted.db"))
    done = cluster.node("sh", "-c", (
        "rm -f /work/holding; export PATH=/work/shim:/bin SHIM_HOLDS=exec; "
        f"sh /work/loom/deploy/kubernetes/restore.sh {NS} /work/interrupted.db & "
        "until [ -e /work/holding ]; do kill -0 $! || exit 99; sleep 0.2; done; "
        "kill -TERM $!; wait $!"))
    assert done.returncode == 1, _out(done)
    assert "nothing is left of" in _out(done) and "is ready" not in _out(done), _out(done)
    assert cluster.names("pvc") == claims and cluster.names("pods") == [f"pod/{POD}"]


def test_two_restores_in_one_second_do_not_touch_each_other(two_nodes, backup, cut):
    """And, with the server running and an emptier node next to it, each volume is made where
    the backups are: the server mounts both."""
    second, random = {"SHIM_STAMP": "20260101t000000z"}, {"SHIM_RANDOM": "0102030405"}
    first = _restored(two_nodes.restore(backup.file, **second, **random))
    # The label a clean-up selects by has the whole identity, not the random part alone.
    assert _created_pod(two_nodes)["metadata"]["labels"]["loom-restore-unfinished"] == (
        first.removeprefix("loom-data-restored-"))
    # A finished restore is out of reach of every later clean-up, and of the header's advice
    # after a `kill -9`: also with the same random part, and with the same name altogether.
    assert two_nodes.names("pvc,pod", "-l", "loom-restore-unfinished") == []
    assert two_nodes.restore(cut, **random).returncode != 0
    taken = two_nodes.restore(cut, **second, **random)
    assert taken.returncode != 0 and "already exists" in _out(taken), _out(taken)
    assert f"persistentvolumeclaim/{first}" in two_nodes.names("pvc"), (
        "a restore removed a claim it did not make")
    other = _restored(two_nodes.restore(backup.file, **second))
    assert first != other and {f"persistentvolumeclaim/{c}" for c in (first, other)} <= set(
        two_nodes.names("pvc")), "a restore removed a claim it did not make"
    home = two_nodes.node_of(BACKUPS_CLAIM)
    assert [two_nodes.node_of(c) for c in (first, other)] == [home, home]
    # Local disks would give that without the pin. A network disk needs it.
    assert _created_pod(two_nodes)["spec"]["affinity"] == {"nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchFields": [
            {"key": "metadata.name", "operator": "In",
             "values": [two_nodes.pod()["spec"]["nodeName"]]}]}]}}}
    _ok(two_nodes.kubectl("delete", "pvc", first, other))


def _created_pod(live: Cluster) -> dict:
    """The pod restore.sh asked for last, as the shim saw it."""
    objects = _json_stream(_ok(live.node("kubectl", "create", "--dry-run=client", "-o", "json",
                                         "-f", "/work/created.yaml")))
    items = [i for o in objects for i in (o["items"] if o["kind"] == "List" else [o])]
    return _one(items, "Pod")


@pytest.fixture(scope="session")
def marked(cluster, backup) -> str:
    """An entry written after the backup, by the runbook's own command."""
    _ok(cluster.printed(docs.block(docs.kubernetes_runbook(), "/api/entries\", data="),
                        TOKEN=cluster.token, REMOTE=GOAL_REMOTE, MARKER=SECOND))
    assert len(cluster.search(SECOND)) == 1
    return SECOND


# Commands that only say how they were called; `apply` fails when it is told to.
PASTED = """
mkdir -p /tmp/bin /tmp/loom/deploy/kubernetes /tmp/site && cd /tmp/site
for tool in kubectl curl tar ../loom/deploy/kubernetes/restore.sh; do
  case $tool in */*) file=$tool ;; *) file=/tmp/bin/$tool ;; esac
  cat > $file <<'SH'
#!/bin/sh
echo "${0##*/} $*" >> /tmp/calls
case "$*" in *" -i "*) cat > /dev/null ;; *apply*) exit "$APPLY" ;; esac
SH
  chmod +x $file
done
export PATH=/tmp/bin:$PATH HOME=/tmp
{ echo 'set -u'; cat /dev/stdin; } | $SHELL_UNDER_TEST 2>&1
echo CALLS; cat /tmp/calls
"""


@pytest.mark.parametrize("shell", ["bash --norc -i", "zsh -f -i"], ids=["bash", "zsh"])
def test_every_block_of_the_runbook_can_be_pasted(cluster, shell):
    """Into a fresh interactive shell, which in zsh takes no comment; after a lost node, from
    step 3 on; and a step that fails ends its block."""
    runbook = docs.kubernetes_runbook()
    before, after = runbook.split("**3. Fill a new claim**")

    def paste(text: str, apply: int) -> tuple[str, str]:
        commands = re.sub(r"<[^<>\n]+>", "x", "\n".join(docs.blocks(text)))
        done = _docker("run", "--rm", "-i", "--network", "none", "-e", f"APPLY={apply}", "-e",
                       f"SHELL_UNDER_TEST={shell}", "--entrypoint", "sh",
                       f"{IMAGE_NAME}:{cluster.name}-operator", "-c", PASTED,
                       input=commands.encode())
        screen, calls = _ok(done).split("CALLS\n")
        assert not re.search("command not found|parse error|syntax error|parameter not set"
                             "|unbound|no matches", screen), screen
        return screen, calls

    for text in (before, after):
        _, calls = paste(text, apply=0)
        assert "kubectl apply -k ." in calls
    assert "restore.sh loom" in calls and "delete pod loom-0" in calls, calls
    _, calls = paste(after, apply=1)
    assert "apply -k ." in calls and "delete pod" not in calls and "wait" not in calls, calls


def _drill(live: Cluster, new: str, word: str = FIRST, namespace: str = NS
           ) -> subprocess.CompletedProcess:
    printed = docs.block(docs.kubernetes_runbook(), "DRILL PASSED")
    return live.printed(printed.replace("kubectl -n loom ", f"kubectl -n {namespace} "),
                        TOKEN=live.token, NEW=new, WORD=word, MARKER=SECOND)


def test_the_drill_fails_on_the_server_that_was_not_restored(cluster, marked):
    """A missed edit leaves the server on its old volume, where the known word is too."""
    out = _out(done := _drill(cluster, "loom-data-restored-20260101t000000z-0123456789"))
    assert done.returncode != 0 and "DRILL FAILED" in out and "DRILL PASSED" not in out, out
    assert "does not mount" in out and "the marker is there" in out, out
    out = _out(done := _drill(cluster, cluster.claim(), word="zebranowhere"))
    assert done.returncode != 0 and "the search finds nothing" in out, out


@dataclass
class Restored:
    claim: str
    output: str
    pod: dict                    # the one-off pod's spec
    template: dict               # the server's
    old_volume: str              # the fingerprint of the volume the server left, stopped


@pytest.fixture(scope="session")
def restored(two_nodes, backup, marked) -> Restored:
    """The server stopped, so that "as it was" can be checked byte for byte; the restore; and
    the one edit the guide and the script name."""
    live = two_nodes
    assert live.claim() == DATA_CLAIM
    _ok(live.kubectl("scale", "statefulset/loom", "--replicas=0"))
    _ok(live.kubectl("wait", "--for=delete", f"pod/{POD}", "--timeout=60s"))
    old_volume = live.fingerprint(DATA_CLAIM)
    done = live.restore(backup.file)
    new = _restored(done)
    assert live.names("pods") == [], "its pod must be gone"
    result = Restored(new, _out(done), _created_pod(live)["spec"],
                      live.get("statefulset", "loom")["spec"]["template"]["spec"], old_volume)
    _replace(live.site / "kustomization.yaml",
             (f"claimName: {DATA_CLAIM}\n", f"claimName: {new}\n"))
    live.apply()
    live.wait_ready()
    return result


def test_a_restore_goes_into_a_new_volume_the_server_can_mount_with_the_backups(
        two_nodes, restored):
    assert "restored 1 users, 1 projects, 1 entries" in restored.output, restored.output
    assert two_nodes.claim() == restored.claim != DATA_CLAIM
    assert two_nodes.node_of(restored.claim) == two_nodes.node_of(BACKUPS_CLAIM)
    old, new = (two_nodes.get("pvc", c)["spec"] for c in (DATA_CLAIM, restored.claim))
    for claim in (old, new):
        assert claim["storageClassName"] == DATA_CLASS
        assert claim["resources"]["requests"]["storage"] == DATA_SIZE
        assert claim["accessModes"] == ["ReadWriteOnce"]


def test_the_restores_pod_follows_the_servers_rules(restored):
    for name in ("securityContext", "imagePullSecrets", "nodeSelector", "tolerations",
                 "affinity"):
        assert restored.template[name] and restored.pod[name] == restored.template[name], name
    [container] = restored.pod["containers"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["name"]: m.get("readOnly", False) for m in container["volumeMounts"]}
    assert mounts == {"data": False, "backups": True}, "the backups are never written"
    # The image names no database (D28): the file goes where the server's own setting says.
    assert container["env"] == [{"name": "LOOM_DB", "valueFrom": {
        "configMapKeyRef": {"name": "loom-config", "key": "LOOM_DB"}}}]


def test_the_drill_passes_on_the_restored_server(two_nodes, restored):
    out = _out(done := _drill(two_nodes, restored.claim))
    assert done.returncode == 0 and "DRILL PASSED" in out, out
    [health, projects] = two_nodes.edge(two_nodes.clients[0], [
        {"path": "/api/health"}, {"path": "/api/projects", "token": two_nodes.token}])
    assert health.get("status") == 200 and health["body"]["status"] == "ok", health
    assert [p["id"] for p in projects["body"]["projects"]] == [two_nodes.project_id]
    hits = two_nodes.search(FIRST)
    assert len(hits) == 1 and FIRST in hits[0]["content_md"], hits
    assert two_nodes.search(SECOND) == [], "the server must be reading the restored data"


def test_the_backups_follow_the_restored_volume(two_nodes, restored, tmp_path):
    """The one by hand, and the one that nobody asked for: the container's log has only what
    its own loop did."""
    _until(lambda: _log_times(two_nodes, "integrity_check ok"), "the loop's own backup",
           RETRY_S + 30)
    [scheduled, *_] = re.findall(r"wrote /backups/loom/(loom-\S+\.db) ", two_nodes.log(BACKUP))
    by_hand = _back_up_now(two_nodes)
    assert scheduled != by_hand
    _pull(two_nodes, tmp_path)
    for name in (scheduled, by_hand):
        assert _entries_with(tmp_path / name, FIRST) == 1
        assert _entries_with(tmp_path / name, SECOND) == 0, "it copied the volume the server left"


def test_the_volume_the_server_left_stays_as_it_was(two_nodes, restored):
    assert two_nodes.fingerprint(DATA_CLAIM) == restored.old_volume


def test_going_back_is_the_same_edit_and_finds_the_old_data(two_nodes, restored, cut):
    _replace(two_nodes.site / "kustomization.yaml",
             (f"claimName: {restored.claim}\n", f"claimName: {DATA_CLAIM}\n"))
    two_nodes.apply()
    # Applied, and the pod not replaced yet: it is still on the restored claim.
    out = _out(two_nodes.restore(cut))
    assert f"{POD} still uses {restored.claim}" in out, out
    _ok(two_nodes.kubectl("delete", "pod", POD))
    two_nodes.wait_ready()
    assert two_nodes.claim() == DATA_CLAIM
    assert len(two_nodes.search(SECOND)) == 1


def test_a_saved_overlay_that_names_a_restored_claim_works_in_a_new_cluster(
        two_nodes, backup, cut):
    """Disaster recovery, and the monthly drill, after an earlier restore. A namespace of its
    own stands for the new cluster: nothing there has the claim the overlay names. Its volumes
    are made by hand, so their class is an explicit "", which must not become the default."""
    live, namespace = two_nodes, "loom-elsewhere"
    lost = "loom-data-restored-20260101t000000z-0123456789"
    site = live.site.parent / "site-elsewhere"
    shutil.copytree(live.site, site)
    text = (site / "kustomization.yaml").read_text(encoding="utf-8")
    text, edits = re.subn(r"claimName: \S+\n", f"claimName: {lost}\n", text)
    assert edits == 1
    (site / "kustomization.yaml").write_text(text, encoding="utf-8")
    _replace(site / "kustomization.yaml", ("namespace: loom\n", f"namespace: {namespace}\n"),
             ("  - ingress.yaml\n", ""),
             (f'storageClassName: "{DATA_CLASS}"\n', 'storageClassName: ""\n'))
    # Three: the base's own claim, `loom-data`, takes one, and the refused restore another, which
    # stays `Released` because a volume made by hand is retained.
    by_hand = ("by-hand-1", "by-hand-2", "by-hand-3")
    volumes = [{
        "apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": name},
        "spec": {"capacity": {"storage": DATA_SIZE}, "accessModes": ["ReadWriteOnce"],
                 "storageClassName": "", "local": {"path": f"/work/{name}"},
                 "nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [{
                     "key": "kubernetes.io/hostname", "operator": "In",
                     "values": ["node-a"]}]}]}}}} for name in by_hand]

    def run(commands: str) -> str:
        _ok(_docker("cp", f"{site}/.", f"{live.name}:/work/site-elsewhere/"))
        return _ok(live.node("sh", "-c", f"cd /work/site-elsewhere\n{commands}"))

    _ok(live.node("mkdir", "-p", "/work/site-elsewhere"))
    try:
        for volume in volumes:
            _ok(live.node("mkdir", "-p", volume["spec"]["local"]["path"]))
            _ok(live.node("kubectl", "apply", "-f", "-", input=json.dumps(volume).encode()))
        run(f"kubectl create namespace {namespace} && kubectl apply -k . && "
            f"kubectl -n {namespace} wait --for=create pod/{POD} --timeout=60s")
        claims = _ok(live.node("kubectl", "-n", namespace, "get", "pvc", "-o", "name"))
        unread = live.restore(backup.file, namespace, SHIM_FAILS="jsonpath={.spec}")
        assert unread.returncode != 0 and "cannot read the claim" in _out(unread), _out(unread)
        refused = live.restore(cut, namespace)
        assert refused.returncode != 0 and "nothing is left" not in _out(refused), _out(refused)
        assert re.search(r"NOT ITS VOLUME \(by-hand-\d=Retain", _out(refused)), _out(refused)
        assert claims == _ok(live.node("kubectl", "-n", namespace, "get", "pvc", "-o", "name"))
        done = live.restore(backup.file, namespace)
        new = _restored(done)
        assert f"waits for {lost}, which does not exist here" in _out(done), _out(done)
        spec = json.loads(_ok(live.node("kubectl", "-n", namespace, "get", "pvc", new, "-o",
                                        "json")))["spec"]
        assert spec["storageClassName"] == "" and spec["volumeName"].startswith("by-hand")
        assert spec["resources"]["requests"]["storage"] == DATA_SIZE
        _replace(site / "kustomization.yaml", (f"claimName: {lost}\n", f"claimName: {new}\n"))
        run(f"kubectl apply -k . && kubectl -n {namespace} delete pod {POD} --ignore-not-found && "
            f"kubectl -n {namespace} wait --for=create pod/{POD} --timeout=60s && "
            f"kubectl -n {namespace} wait --for=condition=Ready pod/{POD} --timeout=120s")
        drill = _drill(live, new, namespace=namespace)
        assert drill.returncode == 0 and "DRILL PASSED" in _out(drill), _out(drill)
    finally:
        live.node("kubectl", "delete", "namespace", namespace, "--timeout=60s")
        live.node("kubectl", "delete", "pv", *by_hand, "--timeout=60s")
