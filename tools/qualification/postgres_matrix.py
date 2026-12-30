#!/usr/bin/env python3
"""What Loom does on PostgreSQL 14, 15, 16 and 17: a local, disposable qualification.

    PYTHONPATH="$PWD/client:$PWD" python tools/qualification/postgres_matrix.py

It is no statement of support. The recorded result, and what it leaves open, are in
docs/qualification/postgres-matrix.md.

1. **The product as it is.** The real ``server.admin`` and server processes start on each
   version. Below ``storage.MIN_POSTGRES`` they must refuse and write nothing.
2. **An experiment.** Below that minimum, the same processes run again with the minimum
   lowered (:data:`OVERRIDE`), in the memory of a child process and only against a container
   of this run. The product, its files and this process keep their minimum.

Every server is a container on a loopback port of a local Docker engine, with its data in
memory and synthetic rows. All of them carry the label ``loom.postgres-matrix=<run>``, and an
image that this run had to pull is removed at the end.

Exit code: 0 no check failed; 1 one did, on 14, 15 or 16; 2 the run proves nothing: it could not
finish, a check failed on 17, which is the control, or something of it was left behind.
"""
from __future__ import annotations

import multiprocessing
import os
import secrets
import subprocess
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

MAJORS = (14, 15, 16, 17)
KEY = "loom.postgres-matrix"
REPO = Path(__file__).resolve().parents[2]
# The servers keep their data in memory. The storage tests make a database for each test, nearly
# 1 GB in all, and any other job needs about 0.35 GB. All jobs at once took the memory of an
# 8 GB Docker VM and stopped the engine for everybody on it: do not raise this number for speed.
LIGHT_JOBS = 4                       # at a time, beside one job of the storage tests
FREE_KIB = 3 * 1024 * 1024

# EXPERIMENT ONLY. Runs `python -m MODULE ARGS` with another minimum, in that process alone.
OVERRIDE = ("import runpy, sys; from server import storage; "
            "storage.MIN_POSTGRES = int(sys.argv[1]); sys.argv = sys.argv[2:]; "
            "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)")

# The repository's own PostgreSQL tests. Their expected values are literals.
TESTS = "server/tests/test_"
SUITES = {
    "processes": [f"{TESTS}storage_parity.py", "-k", "not sqlite"],
    "storage": [f"{TESTS}storage_core_pg.py"],
    "search and text": [f"{TESTS}pg_search.py", f"{TESTS}pg_text.py"],
}
# It asserts that the disposable server is a 17, which is not about Loom.
ONLY_ON_17 = "test_each_postgres_block_is_its_own_empty_database"


@dataclass(frozen=True)
class Check:
    name: str
    status: str                      # pass, fail; refused or starts for the product as it is
    evidence: str


def with_floor(command: list[str], major: int) -> list[str]:
    """``[python, -m, module, …]`` with the experiment's minimum."""
    python, dash_m, *rest = command
    assert dash_m == "-m"
    return [python, "-c", OVERRIDE, str(major), *rest]


# --- the repository's tests, in a pytest of their own ---------------------------------------
def pytest_configure(config) -> None:
    """This module is a plugin of the pytest that :func:`run_suite` starts, and of no other."""
    from server import storage
    from server.tests import pg_support

    major = int(os.environ["LOOM_MATRIX_MAJOR"])
    pg_support.IMAGE, pg_support.LABEL = f"postgres:{major}", os.environ["LOOM_MATRIX_LABEL"]
    storage.MIN_POSTGRES = min(major, storage.MIN_POSTGRES)


def pytest_collection_modifyitems(items) -> None:
    major = int(os.environ["LOOM_MATRIX_MAJOR"])
    if major == 17:
        return
    items[:] = [item for item in items if item.name != ONLY_ON_17]
    for deployment in {item.module.Deployment for item in items
                       if hasattr(item.module, "Deployment")}:
        plain = deployment._command

        def command(self, *args, plain=plain):
            made = plain(self, *args)
            return {**made, "args": with_floor(made["args"], major)}

        deployment._command = command


def suite_result(name: str, junit: Path) -> Check:
    if not junit.exists():
        return Check(name, "fail", "pytest wrote no result")
    cases = list(ElementTree.parse(junit).iter("testcase"))
    bad = [case.get("name") for case in cases
           if any(case.find(kind) is not None for kind in ("failure", "error", "skipped"))]
    if bad or not cases:
        return Check(name, "fail", f"{len(bad)} of {len(cases)} tests did not pass: "
                                   f"{', '.join(bad[:10])}")
    return Check(name, "pass", f"{len(cases)} tests")


def run_suite(major: int, label: str, name: str) -> list[Check]:
    with tempfile.TemporaryDirectory(prefix="loom-matrix-") as folder:
        junit = Path(folder, "junit.xml")
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "postgres_matrix", "-p",
             "no:cacheprovider", f"--basetemp={folder}/tmp", f"--junitxml={junit}",
             *SUITES[name]], cwd=REPO, capture_output=True, timeout=600,
            env={**os.environ, "LOOM_GATE": "1", "LOOM_MATRIX_MAJOR": str(major),
                 "LOOM_MATRIX_LABEL": label, "PYTHONPATH": os.pathsep.join(
                     map(str, (REPO / "client", REPO, Path(__file__).parent)))})
        return [suite_result(f"repository tests: {name}", junit)]


# --- one server, looked at from outside -----------------------------------------------------
CATALOG = (
    """SELECT table_name, column_name, data_type, is_nullable, column_default, collation_name,
        is_identity FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2""",
    """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2""",
    """SELECT tablename::text, indexname::text, indexdef FROM pg_indexes
        WHERE schemaname = 'public' ORDER BY 1, 2""")


def ask(url: str, sql: str) -> list[tuple]:
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        found = conn.execute(sql)
        return found.fetchall() if found.description else []


def catalog(url: str) -> list[list[tuple]]:
    return [ask(url, sql) for sql in CATALOG]


def state(url: str) -> tuple:
    """The next transaction id, and the relations. PostgreSQL gives an id to every transaction
    that writes, in any database of the server, so an id that did not move is no write."""
    return (ask(url, "SELECT pg_snapshot_xmax(pg_current_snapshot())::text")[0][0],
            ask(url, "SELECT relname::text FROM pg_class "
                     "WHERE relnamespace = 'public'::regnamespace ORDER BY 1"))


@contextmanager
def disposable(major: int, label: str) -> Iterator[str]:
    """`pg_support.postgres()` with another image and the label of this run."""
    from server.tests import pg_support

    with mock.patch.multiple(pg_support, IMAGE=f"postgres:{major}", LABEL=label):
        with pg_support.postgres() as url:
            ask(url, "ALTER SYSTEM SET autovacuum = off")     # it would use transaction ids
            ask(url, "SELECT pg_reload_conf()")
            yield url


# --- the checks of one version --------------------------------------------------------------
def product_start(product, url: str, refuses: bool) -> str:
    """Start the unmodified processes. Returns the evidence, or raises."""
    from server.tests import test_storage_parity as parity

    says = "PostgreSQL 17 or later is needed"
    before = state(url)
    admin = product.try_admin("listusers")
    process, _, log = product.try_serve()
    try:
        exited = process.poll()
    finally:
        parity._stop(process)
    after = state(url)
    if not refuses:
        assert (admin.returncode, exited) == (0, None), "the product did not start"
        assert before[1] or after[0] != before[0], "a new schema used no transaction id"
        return "admin exit 0, and the server answers its health check"
    assert (admin.returncode, admin.stderr) == (1, f"error: {says}\n"), "admin did not refuse"
    assert exited and says in log.read_text(), "the server did not refuse"
    assert before == after, "the refused start wrote to the database"
    return (f"admin exit 1, server exit {exited}, \"{says}\"; next transaction id {before[0]} "
            f"and {len(before[1])} relations, before and after")


NUL_TEXT = "beta: the café queue\x00 is durable"


def write(server, user: dict) -> str:
    from server.tests import test_storage_parity as parity

    with server.serve() as client:
        def post(*args, **more) -> int:
            return client.post("/api/entries", headers=user,
                               json=parity._entry("alpha", *args, **more)).status_code

        def link() -> int:
            return client.post("/api/links", headers=user, json={
                "from_entry": ids["s3"], "to_entry": ids["s1"], "kind": "supersedes",
                "rationale": "synthetic"}).status_code

        assert parity._register(client, user, "alpha") == 1
        remote = {"remote_url": "https://github.com/example/alpha"}
        assert client.post("/api/projects", headers=user, json=remote).status_code == 409
        item = "- [decision] The webhooks are retried."
        first = ("s1", f"alpha\n{item}", [("decision", item)])
        assert [post(*first, extract="synthetic: ñ"), post(*first)] == [201, 409]
        assert [post("s2", NUL_TEXT), post("s2", NUL_TEXT)] == [201, 409]
        race = parity._race(8, lambda _: post("s3", "gamma after alpha"))
        assert sorted(race) == [201] + [409] * 7, f"eight equal writes gave {sorted(race)}"
        ids = {row["session_id"]: row["id"]          # a refused insert can leave a gap
               for row in parity._entries(client, user, 1)["entries"]}
        assert [link(), link()] == [201, 409]
    again = server.try_admin("adduser", "--name", "ana", "--email", "ana@example.test")
    assert again.returncode != 0 and "Traceback" not in again.stderr
    return ("project, entries, item, extract and link stored once; each repeat refused as a "
            "duplicate, also 8 at the same time")


FOUND = {"webhook": "s1", "cafe": "s2", "alph*": "s1 s3", '"webhooks are retried"': "s1",
         "alpha NOT gamma": "s1", "gamma OR durable": "s2 s3", "NEAR(gamma alpha, 1)": "s3",
         "absent": ""}


def read(client, user: dict) -> str:
    from server.tests import test_storage_parity as parity

    for query, sessions in FOUND.items():
        rows = parity._entries(client, user, 1, q=query)["entries"]
        found = " ".join(sorted(row["session_id"] for row in rows))
        assert found == sessions, f"{query} found {found!r}, not {sessions!r}"
    parity._ok(client.get("/api/projects/1/entries", headers=user, params={"q": '"open'}), 422)
    assert [i["match"] for i in parity._items(client, user, 1, 1, q="webhook")] == [True]
    texts = {e["session_id"]: e["content_md"]
             for e in parity._entries(client, user, 1)["entries"]}
    assert texts["s2"] == NUL_TEXT
    extract = parity._ok(client.get("/api/entries/1/extract", headers=user))["extract"]
    assert extract == "synthetic: ñ"
    return f"{len(FOUND)} queries, an item search, a malformed query, and the exact texts"


def migrate_again(server, url: str) -> str:
    """A repeated start, then a real step: from version 1 of the schema to the present one."""
    made, before = catalog(url), state(url)
    server.admin("listusers")
    assert state(url) == before, "a repeated start wrote to the database"
    ask(url, "DROP TABLE access_requirement")
    ask(url, "UPDATE loom_schema SET version = 1")
    for _ in range(2):
        server.admin("listusers")
        assert ask(url, "SELECT version, text_format FROM loom_schema") == [(2, 1)]
        assert catalog(url) == made, "the migrated schema is not the created one"
    assert ask(url, "SELECT count(*) FROM entries") == [(3,)]
    return "a repeated start uses no transaction id; version 1 to 2 gives the same schema and rows"


def recover(client: int, label: str, live, spare, live_url: str, spare_url: str, deploy,
            user: dict) -> str:
    """The scripts of docs/POSTGRES-BACKUP.md as printed, with the tools of ``client``, and
    then the server on the restored database."""
    from server.tests import test_postgres_backup as backup
    from server.tests import test_storage_parity as parity

    class Machine(backup.Operator):
        def bash(self, server, *command):
            return backup._docker(
                "run", "--rm", "--label", label, "--network", f"container:{server.container}",
                "--user", f"{os.getuid()}:{os.getgid()}", "--tmpfs", "/var/lib/postgresql/data",
                "--volume", f"{self.root}:/work", "--env", "HOME=/work/home",
                "--entrypoint", "bash", f"postgres:{client}", *command)

    def last_error(done) -> str:
        lines = done.stderr.strip().splitlines()
        return next((line for line in lines if "error:" in line), lines[-1] if lines else "")

    with tempfile.TemporaryDirectory(prefix="loom-matrix-") as folder:
        machine = Machine(Path(folder).resolve())
        for name in ("home", "bin", "dumps/loom"):
            (machine.root / name).mkdir(parents=True)
        for script in backup.SCRIPTS:
            (machine.root / "bin" / script).write_text(backup._script(script))
        before = state(live_url), set(spare.databases())
        machine.configure("loom_live", live)
        done = machine.run("loom-pg-backup", "/work/dumps/loom", live)
        assert done.returncode == 0, f"loom-pg-backup: {last_error(done)}"
        [dump] = machine.dumps.glob("loom-*/loom-*.dump")
        machine.configure("loom_restore", spare)
        done = machine.run("loom-pg-restore", f"/work/{dump.relative_to(machine.root)}", spare)
        assert state(live_url) == before[0], "the backup changed the live database"
        [name] = spare.databases() - before[1]
        login = urlsplit(spare_url)
        restored = parity.Secret(urlunsplit(login._replace(path=f"/{name}")))
        if done.returncode != 0:
            raise AssertionError(f"loom-pg-restore: {last_error(done)}. The new database has "
                                 f"{len(state(restored)[1])} relations")
        assert catalog(restored) == catalog(live_url), "the restored schema differs"
        as_owner = login._replace(path=f"/{name}", netloc=(
            f"{spare.role}:{spare.password}@{login.hostname}:{login.port}"))
        with deploy(parity.Secret(urlunsplit(as_owner))).serve() as api:
            read(api, user)
            repeat = parity._entry("alpha", "s2", NUL_TEXT)
            assert api.post("/api/entries", headers=user, json=repeat).status_code == 409
            assert parity._post(api, user, "alpha", "s4", "after the restore") > 3
    return "backup, restore into a new database on a second server, then read, search and write"


def run_checks(major: int, label: str) -> tuple[str, list[Check], list]:
    """``(version, checks, catalog)`` of one version, on two servers."""
    from server import storage
    from server.tests import pg_support
    from server.tests import test_postgres_backup as backup
    from server.tests import test_storage_parity as parity

    os.environ["LOOM_GATE"] = "1"
    refuses = major < storage.MIN_POSTGRES
    checks: list[Check] = []
    made: dict = {}

    def attempt(name: str, function: Callable[..., str], *args, status: str = "pass") -> None:
        try:
            checks.append(Check(name, status, function(*args)))
        except Exception as exc:
            at = traceback.extract_tb(exc.__traceback__)[-1]
            said = str(exc) or f"{type(exc).__name__} at {Path(at.filename).name}: {at.line}"
            checks.append(Check(name, "fail", " ".join(said.split())[:300]))

    def server_on(url: str) -> backup.Server:
        port = urlsplit(url).port
        listed = pg_support.local_docker()("ps", "--filter", f"label={label}", "--format",
                                           "{{.ID}} {{.Ports}}").stdout.splitlines()
        [container] = [x.split()[0] for x in listed if f"127.0.0.1:{port}->5432/tcp" in x]
        address = pg_support.local_docker()(
            "inspect", "--format",
            "{{len .Mounts}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            container).stdout.split()
        assert address[0] == "0", "the server has a volume"
        return backup.Server(container, address[1], "", secrets.token_hex(16))

    def with_role(server: backup.Server, role: str) -> backup.Server:
        [create] = [sql for sql in backup._blocks("sql") if f"CREATE ROLE {role} " in sql]
        server.sql(create)
        server.sql(f"ALTER ROLE {role} PASSWORD '{server.password}'")
        return replace(server, role=role)

    with (tempfile.TemporaryDirectory(prefix="loom-matrix-") as folder,
          disposable(major, label) as url, disposable(major, label) as spare_url):
        root = Path(folder).resolve()

        def deploy(target: str, experiment: bool = refuses) -> parity.Deployment:
            class Experiment(parity.Deployment):
                def _command(self, *args):
                    plain = super()._command(*args)
                    return {**plain, "args": with_floor(plain["args"], major)}

            home = root / secrets.token_hex(4)
            home.mkdir()
            return (Experiment if experiment else parity.Deployment)(home, {
                "LOOM_DB_BACKEND": "postgresql", "LOOM_PUBLIC_URL": parity.PUBLIC_URL,
                "LOOM_DATABASE_URL": target}, None)

        product, server = deploy(url, experiment=False), deploy(url)
        as_it_is = "refused" if refuses else "starts"
        attempt("start of the product, empty database", product_start, product, url, refuses,
                status=as_it_is)

        def create() -> str:
            made["user"] = server.add_user("ana")
            made["catalog"] = catalog(url)
            return f"{len(made['catalog'][0])} columns, {len(made['catalog'][2])} indexes"

        def search() -> str:
            with server.serve() as api:
                return read(api, made["user"])

        attempt("schema: created", create)
        attempt("inserts and duplicates", lambda: write(server, made["user"]))
        attempt("schema: repeated and migrated", migrate_again, server, url)
        attempt("search and exact text", search)
        attempt("start of the product, database with rows", product_start, product, url, refuses,
                status=as_it_is)

        def recovery(client: int) -> str:
            if "servers" not in made:
                made["servers"] = (with_role(server_on(url), "loom_backup"),
                                   with_role(server_on(spare_url), "loom_restored"))
            return recover(client, label, *made["servers"], url, spare_url, deploy, made["user"])

        attempt("recovery, client of the same version", recovery, major)
        guide = "recovery, client 17 (the guide)"
        if major == 17:
            checks.append(Check(guide, checks[-1].status, "the same run"))
        else:
            attempt(guide, recovery, 17)
        return ask(url, "SHOW server_version")[0][0].split()[0], checks, made.get("catalog")


# --- the report -----------------------------------------------------------------------------
def render(versions: dict[int, str], results: dict[int, list[Check]]) -> str:
    majors = sorted(results)
    names = list(dict.fromkeys(check.name for major in reversed(majors)
                               for check in results[major]))
    lines = [f"| Check | {' | '.join(versions[major] for major in majors)} |",
             "|---" * (len(majors) + 1) + "|"]
    for name in names:
        found = [next((c.status for c in results[major] if c.name == name), "not run")
                 for major in majors]
        cells = ["**fail**" if status == "fail" else status for status in found]
        lines.append(f"| {name} | {' | '.join(cells)} |")
    failed = [f"- **{major}, {check.name}:** {check.evidence}" for major in majors
              for check in results[major] if check.status == "fail"]
    return "\n".join([*lines, "", *failed])


def exit_code(results: dict[int, list[Check]]) -> int:
    failed = {major for major, checks in results.items()
              for check in checks if check.status == "fail"}
    return 2 if 17 in failed else int(bool(failed))      # 17 is the control


def job(function: Callable, *args):
    """``function(*args)``. A stop of pytest's is no Exception, and cannot leave a process."""
    try:
        return function(*args)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        raise RuntimeError(f"{function.__name__}{args[:1]}: {exc}") from None


def measure(label: str) -> tuple[dict[int, str], dict[int, list[Check]]]:
    versions, results = {}, {}
    # A new interpreter for each job, so no job finds what another one patched.
    new = {"mp_context": multiprocessing.get_context("spawn"), "max_tasks_per_child": 1}
    with ProcessPoolExecutor(1, **new) as heavy, ProcessPoolExecutor(LIGHT_JOBS, **new) as light:
        try:
            suites = {(major, name): (heavy if name == "storage" else light).submit(
                job, run_suite, major, label, name) for name in SUITES for major in MAJORS}
            own = {major: light.submit(job, run_checks, major, label) for major in MAJORS}
            catalogs = {}
            for major in MAJORS:
                versions[major], results[major], catalogs[major] = own[major].result()
            for major in MAJORS:
                same = catalogs[major] is not None and catalogs[major] == catalogs[17]
                results[major].insert(2, Check(
                    "schema: the same as on 17", "pass" if same else "fail",
                    "columns, constraints and indexes, as PostgreSQL prints them"))
                for name in SUITES:
                    results[major] += suites[major, name].result()
        except BaseException:
            for pool in (heavy, light):
                pool.shutdown(wait=False, cancel_futures=True)
            raise
    return versions, results


def require_memory(docker, label: str) -> None:
    asked = docker("run", "--rm", "--label", label, "--network", "none", "--tmpfs",
                   "/var/lib/postgresql/data", "--entrypoint", "awk", "postgres:17",
                   "/^MemAvailable/ {print $2}", "/proc/meminfo")
    if asked.returncode != 0 or int(asked.stdout) < FREE_KIB:
        raise RuntimeError(f"the Docker engine needs {FREE_KIB // 1024 ** 2} GB of free memory")


def clean(docker, label: str, pulled: list[str]) -> tuple[list[str], list[str]]:
    """``(containers, images)`` of this run that were still there. Each block has removed its
    own container, so one that is found here is a fault, and is removed."""
    listed = docker("ps", "--all", "--quiet", "--filter", f"label={label}")
    if listed.returncode != 0:
        return [f"unknown: {listed.stderr.strip()}"], pulled
    left = listed.stdout.split()
    if left:
        docker("rm", "--force", "--volumes", *left)
    return left, [image for image in pulled if docker("rmi", image).returncode != 0]


def main() -> int:
    from server.tests import pg_support

    os.environ["LOOM_GATE"] = "1"                    # an engine that is missing is an error
    try:
        docker = pg_support.local_docker()
    except BaseException as exc:                     # pytest's own is not an Exception
        print(f"cannot run: {exc}", file=sys.stderr)
        return 2
    label = f"{KEY}={secrets.token_hex(6)}"
    pulled, failure = [], None
    try:
        for image in (f"postgres:{major}" for major in MAJORS):
            if docker("image", "inspect", image).returncode != 0:
                got = docker("pull", image, timeout=600)
                if got.returncode != 0:
                    raise RuntimeError(f"cannot pull {image}: {got.stderr.strip()}")
                pulled.append(image)
        require_memory(docker, label)
        versions, results = measure(label)
    except RuntimeError as exc:
        failure = exc
    finally:
        left, kept = clean(docker, label, pulled)
    if failure is None:
        print(render(versions, results))
        print("\nEvidence:")
        for major, checks in results.items():
            for check in checks:
                print(f"{major}  {check.name}: {check.status}: {check.evidence}")
    print(f"\nCleanup ({label}): {'nothing left' if not left + kept else left + kept}; pulled "
          f"and removed: {', '.join(i for i in pulled if i not in kept) or 'no image'}")
    if failure is not None:
        print(f"cannot run: {failure}", file=sys.stderr)
    return 2 if failure is not None or left or kept else exit_code(results)


if __name__ == "__main__":
    sys.path[:0] = [str(REPO / "client"), str(REPO)]
    raise SystemExit(main())
