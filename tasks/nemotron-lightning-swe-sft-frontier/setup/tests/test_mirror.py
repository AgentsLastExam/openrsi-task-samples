"""Tests of the verify mirror (work package 5, DESIGN_v3 5.6).

Run from the task root: ``python -m pytest setup/tests/test_mirror.py``.

Everything here runs offline on this checkout: the lock against the task
tar and the splits, the per instance archives and PEP 503 pages, the
loopback server under ``python -I -S`` (index, files and the TLS replay of
the GitHub raw responses), real pip resolving from it with requires python
and hashes, the as of T index against a local fake upstream, the throwaway
certificates, and the acceptance summary logic.

Checks that need the cluster plus E2B rig read the result files the rig
wrote and skip without them:

* ``D153_WP5_ACCEPT``: one or more ``summary.json`` files of ``rig-accept``
  (offline equals online for gold and empty, no lock gap, no unexplained
  host);
* ``D153_WP5_ENVCHECK``: ``envcheck.json`` (pip of every testbed env class
  and uv 0.7.13 from the mirror inside a container with no network).
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
D153NEL = ROOT / "environment" / "tools" / "d153nel"
COPIES = ROOT / "tests" / "d153nel"
LOCK = ROOT / "environment" / "locks" / "verify-mirror.lock"
ASSETS = ROOT / "tests" / "assets"
TASKS = ASSETS / "harbor" / "swebench-verified@1.0.tar"
CUTOFF = "2026-07-22T13:16:11Z"
GHRAW_REPOS = {"django/django": 231, "matplotlib/matplotlib": 34, "pydata/xarray": 22,
               "pylint-dev/pylint": 10, "pallets/flask": 1}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write
    return module


pm = _load(D153NEL / "pymirror.py", "d153_wp5_pymirror")
bml = _load(ROOT / "setup" / "build_mirror_lock.py", "d153_wp5_build_mirror_lock")


@pytest.fixture(scope="module")
def lock():
    assert LOCK.is_file(), "environment/locks/verify-mirror.lock is part of work package 5"
    return json.loads(LOCK.read_text())


@pytest.fixture(scope="module")
def splits():
    return json.loads((ASSETS / "splits.json").read_text())


@pytest.fixture(scope="module")
def tasks():
    return bml.read_tasks(TASKS)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# == a synthetic mirror ==


def make_wheel(name: str, version: str, requires_python: str | None) -> bytes:
    buffer = io.BytesIO()
    dist = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requires_python:
        meta += f"Requires-Python: {requires_python}\n"
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{name}/__init__.py", f"VERSION = {version!r}\n")
        archive.writestr(f"{dist}/METADATA", meta)
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nGenerator: d153\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/RECORD", "")
    return buffer.getvalue()


GH_URL = "https://raw.githubusercontent.com/django/django/0668164b4ac93a5be79f5b87fae83c657124d9ab/tests/requirements/py3.txt"
GH_404 = "https://raw.githubusercontent.com/matplotlib/matplotlib/0da6b60e7b29be2067b6ea17/requirements/dev/dev-requirements.txt"
GH_DOTS = "https://raw.githubusercontent.com/matplotlib/matplotlib/f93c0a3d/requirements/dev/../doc/doc-requirements.txt"


@pytest.fixture()
def synthetic(tmp_path):
    """A mirror directory and lock with two instances: one with GitHub raw
    responses (a 200 and a recorded 404), one without."""
    mirror = tmp_path / "mirror"
    (mirror / "files").mkdir(parents=True)
    files = {}
    for version, rp in (("1.0", ">=3"), ("2.0", "<3")):
        data = make_wheel("d153probe", version, rp)
        name = f"d153probe-{version}-py3-none-any.whl"
        (mirror / "files" / name).write_bytes(data)
        files[name] = {"project": "d153probe", "version": version, "sha256": hashlib.sha256(data).hexdigest(),
                       "size": len(data), "requires_python": rp, "yanked": False,
                       "upload_time": "2026-01-01T00:00:00Z", "url": f"https://files.pythonhosted.org/x/{name}"}
    data = make_wheel("Other_Pkg", "0.1", None)
    files["Other_Pkg-0.1-py3-none-any.whl"] = {
        "project": "Other.Pkg", "version": "0.1", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
        "requires_python": None, "yanked": "broken", "upload_time": "2026-01-01T00:00:00Z",
        "url": "https://files.pythonhosted.org/x/Other_Pkg-0.1-py3-none-any.whl"}
    (mirror / "files" / "Other_Pkg-0.1-py3-none-any.whl").write_bytes(data)
    ghraw = {}
    for url, status, body in ((GH_URL, 200, b"asgiref >= 3.2.10\nargon2-cffi >= 16.1.0\n"), (GH_404, 404, b"404: Not Found"),
                              (GH_DOTS, 200, b"sphinx>=1.8.1\n")):
        rel = pm.ghraw_relpath(url)
        (mirror / "ghraw" / rel).parent.mkdir(parents=True, exist_ok=True)
        (mirror / "ghraw" / rel).write_bytes(body)
        ghraw[url] = {"status": status, "content_type": "text/plain; charset=utf-8",
                      "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
    lock = {
        "format": 1, "kind": pm.KIND, "cutoff": CUTOFF, "files": files, "ghraw": ghraw, "python_downloads": {},
        "parser": {"files": ["Other_Pkg-0.1-py3-none-any.whl"]},
        "index_only": {"pip": {"requested_by": "pip", "files": [
            {"filename": "pip-99.0-py3-none-any.whl", "sha256": "c" * 64, "requires_python": ">=3.9", "yanked": False}]}},
        "instances": {
            "with__ghraw-1": {"files": ["d153probe-1.0-py3-none-any.whl", "d153probe-2.0-py3-none-any.whl"],
                              "parser": True, "ghraw": [GH_404, GH_URL, GH_DOTS], "python": []},
            "plain__inst-2": {"files": ["d153probe-1.0-py3-none-any.whl", "d153probe-2.0-py3-none-any.whl"],
                              "ghraw": [], "python": []},
        },
    }
    (mirror / "verify-mirror.lock").write_text(json.dumps(lock))
    return mirror, lock


def unpack(archive: Path, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            assert not member.name.startswith("/") and ".." not in member.name.split("/"), member.name
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:
            tar.extractall(dest)
    return dest


class Daemon:
    """pymirrord under ``python -I -S`` on a free loopback port."""

    def __init__(self, root: Path, python: str = sys.executable) -> None:
        self.port = free_port()
        self.log = root.parent / f"pymirrord-{self.port}.log"
        self.proc = subprocess.Popen([python, "-I", "-S", str(D153NEL / "pymirrord.py"), "--root", str(root),
                                      "--port", str(self.port)], stderr=open(self.log, "w"))
        deadline = time.time() + 20
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/simple/", timeout=2).read()
                break
            except OSError:
                if self.proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError(self.log.read_text())
                time.sleep(0.1)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)


# == pymirror ==


def test_simple_page_is_pep503_with_requires_python_hashes_and_yank():
    page = pm.simple_page("d153probe", [
        ("d153probe-1.0-py3-none-any.whl", {"sha256": "a" * 64, "requires_python": ">=3.8,<4"}),
        ("d153probe-0.9.tar.gz", {"sha256": "b" * 64, "requires_python": None, "yanked": "bad build"}),
    ]).decode()
    assert '<meta name="pypi:repository-version" content="1.0">' in page
    assert ('<a href="../../files/d153probe-1.0-py3-none-any.whl#sha256=' + "a" * 64
            + '" data-requires-python="&gt;=3.8,&lt;4">d153probe-1.0-py3-none-any.whl</a>') in page
    assert 'data-yanked="bad build"' in page
    assert page.index("0.9.tar.gz") < page.index("1.0-py3")  # sorted, deterministic


def test_dot_segments_are_removed_as_urllib3_does():
    assert pm.normalize_url(GH_DOTS).endswith("/f93c0a3d/requirements/doc/doc-requirements.txt")
    assert pm.remove_dot_segments("/a/./b/../../c") == "/c" and pm.remove_dot_segments("/../a") == "/a"
    assert pm.ghraw_relpath(GH_DOTS) == bml.ghraw_relpath(GH_DOTS)
    try:
        from urllib3.util import parse_url
    except ImportError:
        return
    assert parse_url(GH_DOTS).path == urllib.parse.urlsplit(pm.normalize_url(GH_DOTS)).path


def test_normalize_is_pep503():
    assert pm.normalize("Other.Pkg") == "other-pkg"
    assert pm.normalize("setuptools_scm") == "setuptools-scm"
    assert pm.normalize("A--B__c..D") == "a-b-c-d"


def test_archive_layout_and_manifest(synthetic, tmp_path):
    mirror_dir, lock = synthetic
    mirror = pm.Mirror(mirror_dir, work_dir=tmp_path / "work")
    archive = mirror.archive_for("plain__inst-2")
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        members = {m.name: m for m in tar.getmembers()}
        manifest = json.loads(tar.extractfile("manifest.json").read())
        page = tar.extractfile("simple/d153probe/index.html").read().decode()
    assert "simple/index.html" in names and "files/d153probe-1.0-py3-none-any.whl" in names
    assert not any(n.startswith(("/", "pymirror/")) for n in names)  # unpacked at REMOTE_ROOT by the backend
    assert not any(n.startswith(("tls", "ghraw")) for n in names)  # no GitHub raw: no tunnel material
    assert all(m.uid == 0 and m.mtime == pm.ARCHIVE_MTIME for m in members.values())
    assert manifest["instance"] == "plain__inst-2"
    assert manifest["lock_sha256"] == hashlib.sha256((mirror_dir / "verify-mirror.lock").read_bytes()).hexdigest()
    assert manifest["files"]["files/d153probe-1.0-py3-none-any.whl"] == lock["files"]["d153probe-1.0-py3-none-any.whl"]["sha256"]
    assert 'data-requires-python="&lt;3"' in page
    # Same bytes from a fresh process view of the same lock.
    other = pm.Mirror(mirror_dir, work_dir=tmp_path / "work2").archive_for("plain__inst-2")
    assert other.read_bytes() == archive.read_bytes()


def test_archive_with_ghraw_has_tls_and_index(synthetic, tmp_path):
    mirror_dir, lock = synthetic
    archive = pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("with__ghraw-1")
    with tarfile.open(archive) as tar:
        members = {m.name: m for m in tar.getmembers()}
        index = json.loads(tar.extractfile("ghraw/index.json").read())
        assert tar.extractfile(f"ghraw/{pm.ghraw_relpath(GH_404)}").read() == b"404: Not Found"
    assert members["tls/leaf.key"].mode == 0o600
    assert {"tls/ca.pem", "tls/leaf.pem", "simple/other-pkg/index.html"} <= set(members)
    assert index[GH_URL] == {"status": 200, "content_type": "text/plain; charset=utf-8",
                             "file": pm.ghraw_relpath(GH_URL)}
    assert index[GH_404]["status"] == 404


def test_archive_cache_directory_and_pruning(synthetic, tmp_path, monkeypatch):
    mirror_dir, _ = synthetic
    monkeypatch.setenv("D153_MIRROR_WORK", str(tmp_path / "disk"))
    mirror = pm.Mirror(mirror_dir)
    assert mirror.work_dir == tmp_path / "disk"
    first = mirror.archive_for("plain__inst-2")
    old = time.time() - pm.PRUNE_AFTER_SEC - 5
    for index in range(pm.MAX_CACHED + 2):
        stale = tmp_path / "disk" / f"stale-{index}.tar"
        stale.write_bytes(b"x")
        os.utime(stale, (old, old))
    mirror.archive_for("with__ghraw-1")
    left = sorted(p.name for p in (tmp_path / "disk").glob("*.tar"))
    assert len(left) == pm.MAX_CACHED and "with__ghraw-1.tar" in left and first.name in left
    # A later process never reuses an archive it did not build (another
    # certificate, perhaps another lock).
    gh = tmp_path / "disk" / "with__ghraw-1.tar"
    with tarfile.open(gh) as tar:
        before = tar.extractfile("tls/ca.pem").read()
    with tarfile.open(pm.Mirror(mirror_dir).archive_for("with__ghraw-1")) as tar:
        assert tar.extractfile("tls/ca.pem").read() != before


def test_tampered_or_missing_mirror_file_fails_closed(synthetic, tmp_path):
    mirror_dir, _ = synthetic
    path = mirror_dir / "files" / "d153probe-1.0-py3-none-any.whl"
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(pm.MirrorError, match="does not match"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("plain__inst-2")
    path.unlink()
    with pytest.raises(pm.MirrorError, match="missing"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w2").archive_for("plain__inst-2")
    with pytest.raises(pm.MirrorError, match="not in the verify mirror lock"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w3").archive_for("unknown__inst-9")


def test_lock_structure_is_checked(synthetic):
    _, lock = synthetic
    bad = json.loads(json.dumps(lock))
    bad["instances"]["plain__inst-2"]["files"].append("nope-1.0.tar.gz")
    with pytest.raises(pm.MirrorError, match="unknown entries"):
        pm.check_lock(bad)
    bad = json.loads(json.dumps(lock))
    bad["ghraw"]["http://raw.githubusercontent.com/x"] = bad["ghraw"].pop(GH_URL)
    with pytest.raises(pm.MirrorError):
        pm.check_lock(bad)
    with pytest.raises(pm.MirrorError):
        pm.check_lock({**lock, "format": 2})


def test_verify_env_is_per_instance_and_never_plain_http_proxy(synthetic, tmp_path):
    mirror_dir, _ = synthetic
    mirror = pm.Mirror(mirror_dir, work_dir=tmp_path / "w")
    plain = mirror.verify_env(24690, "plain__inst-2")
    assert plain == {"PIP_INDEX_URL": "http://127.0.0.1:24690/simple",
                     "UV_DEFAULT_INDEX": "http://127.0.0.1:24690/simple",
                     "UV_PYTHON_INSTALL_MIRROR": "http://127.0.0.1:24690/python"}
    gh = mirror.verify_env(24690, "with__ghraw-1")
    assert gh["HTTPS_PROXY"] == gh["https_proxy"] == "http://127.0.0.1:24690"
    assert gh["REQUESTS_CA_BUNDLE"] == f"{pm.REMOTE_ROOT}/tls/ca.pem"
    assert gh["NO_PROXY"] == "127.0.0.1,localhost,::1"
    assert "HTTP_PROXY" not in gh and "http_proxy" not in gh
    assert set(gh) - set(plain) == {"HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "REQUESTS_CA_BUNDLE"}
    # A public verify (decision 8) reaches GitHub raw itself: no proxy that
    # would refuse the hosts its tests need (matplotlib 20488 is both a
    # GitHub raw instance and on the public list; its tests imread https).
    assert mirror.verify_env(24690, "with__ghraw-1", network="public") == plain
    assert pm.verify_env(24690, "with__ghraw-1", mirror=mirror, network="none") == gh
    with pytest.raises(pm.MirrorError, match="not in the verify mirror lock"):
        mirror.verify_env(24690, "unknown__inst-9", network="public")


def test_verify_env_fails_closed_without_a_mirror(monkeypatch):
    import contextvars

    monkeypatch.setattr(pm, "_MIRRORS", {})
    monkeypatch.delenv("D153_MIRROR_DIR", raising=False)
    with pytest.raises(pm.MirrorError, match="no verify mirror"):
        pm.verify_env(24690, "with__ghraw-1")
    # No instance named and none in this context: only the index variables.
    fresh = contextvars.Context().run(pm.verify_env, 24690)
    assert set(fresh) == {"PIP_INDEX_URL", "UV_DEFAULT_INDEX", "UV_PYTHON_INSTALL_MIRROR"}


def test_prune_survives_an_archive_that_vanishes(synthetic, tmp_path):
    """Shard processes sharing D153_MIRROR_WORK prune concurrently; a file
    gone between the listing and its stat must not fail the build."""
    mirror_dir, _ = synthetic
    work = tmp_path / "shared"
    work.mkdir()
    (work / "gone.tar").symlink_to(work / "nowhere")
    archive = pm.Mirror(mirror_dir, work_dir=work).archive_for("plain__inst-2")
    assert archive.is_file()


def test_module_interface_matches_the_backend_calls(synthetic, tmp_path, monkeypatch):
    """A caller that asks for ``archive_for(instance, mirror_dir=...)`` and
    then ``verify_env(port)`` in one coroutine gets the instance through the
    context variable, and other tasks do not see it. (The backend builds in
    a worker thread and names the instance and the network; see
    ``test_backend_call_names_the_instance_and_the_network``.)"""
    import asyncio
    import contextvars

    mirror_dir, _ = synthetic

    async def flow(instance):
        archive = pm.archive_for(instance, mirror_dir=str(mirror_dir))
        await asyncio.sleep(0.01)
        return archive, pm.verify_env(24690)

    async def both():
        return await asyncio.gather(flow("with__ghraw-1"), flow("plain__inst-2"))

    (a, env_a), (b, env_b) = contextvars.Context().run(asyncio.run, both())
    assert a.name == "with__ghraw-1.tar" and b.name == "plain__inst-2.tar"
    assert "REQUESTS_CA_BUNDLE" in env_a and "REQUESTS_CA_BUNDLE" not in env_b
    assert pm.daemon_path() == D153NEL / "pymirrord.py"
    assert pm.server_argv(24690) == ["/opt/miniconda3/bin/python3.11", "-I", "-S", "/opt/d153/pymirrord.py",
                                     "--root", "/opt/d153/mirror", "--port", "24690"]


def test_backend_call_names_the_instance_and_the_network(synthetic, tmp_path, monkeypatch):
    """WP2 builds the archive with ``asyncio.to_thread`` (a context variable
    set there does not come back to the event loop) and then asks for
    ``verify_env(port, instance_id=..., root=..., network=...)`` with the
    verify sandbox's network. An offline verify keeps the GitHub raw replay
    variables; a public one (decision 8) gets only the index variables, so
    its network tests reach the internet without the loopback proxy; any
    other network value fails closed."""
    import asyncio
    import contextvars

    mirror_dir, _ = synthetic
    monkeypatch.setattr(pm, "_MIRRORS", {})
    monkeypatch.setenv("D153_MIRROR_WORK", str(tmp_path / "work"))
    proxy_keys = {"HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "REQUESTS_CA_BUNDLE"}

    async def flow(network):
        archive = await asyncio.to_thread(pm.archive_for, "with__ghraw-1", mirror_dir=str(mirror_dir))
        unnamed = pm.verify_env(24690)
        named = pm.verify_env(24690, instance_id="with__ghraw-1", root=pm.REMOTE_ROOT, network=network)
        return archive, unnamed, named

    archive, lost, offline = contextvars.Context().run(asyncio.run, flow("none"))
    _, _, public = contextvars.Context().run(asyncio.run, flow("public"))
    index = {"PIP_INDEX_URL", "UV_DEFAULT_INDEX", "UV_PYTHON_INSTALL_MIRROR"}
    assert archive.name == "with__ghraw-1.tar"
    assert set(lost) == index  # the instance did not come back from the worker thread
    assert set(offline) == index | proxy_keys and offline["REQUESTS_CA_BUNDLE"] == f"{pm.REMOTE_ROOT}/tls/ca.pem"
    assert set(public) == index and {k: offline[k] for k in index} == public
    for bad in ("host", "", None, "Public"):
        with pytest.raises(pm.MirrorError, match="verify network"):
            pm.verify_env(24690, "with__ghraw-1", mirror_dir=str(mirror_dir), network=bad)
    with tarfile.open(archive) as tar:  # the same archive serves both networks
        assert {"tls/ca.pem", "ghraw/index.json"} <= set(tar.getnames())


def test_throwaway_tls_verifies_strictly(tmp_path):
    material = pm.make_tls(["raw.githubusercontent.com"])
    for name, data in material.items():
        (tmp_path / name).write_bytes(data)
    assert b"BEGIN RSA PRIVATE KEY" in material["leaf.key"] and b"PRIVATE" not in material["ca.pem"]
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf.key")
    client = ssl.create_default_context(cafile=str(tmp_path / "ca.pem"))
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        client.verify_flags |= ssl.VERIFY_X509_STRICT
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with server.wrap_socket(conn, server_side=True) as tls:
            tls.sendall(b"ok")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with socket.create_connection(listener.getsockname()) as raw:
        with client.wrap_socket(raw, server_hostname="raw.githubusercontent.com") as tls:
            assert tls.recv(2) == b"ok"
            assert tls.getpeercert()["subjectAltName"] == (("DNS", "raw.githubusercontent.com"),)
    with socket.create_connection(listener.getsockname()) as raw:
        pass
    other = pm.make_tls(["raw.githubusercontent.com"])
    assert other["ca.pem"] != material["ca.pem"]  # a new authority per process


# == pymirrord ==


def test_pymirrord_uses_only_the_standard_library():
    tree = ast.parse((D153NEL / "pymirrord.py").read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:
        pytest.skip("Python without sys.stdlib_module_names")
    assert names <= set(stdlib) | {"__future__"}, names - set(stdlib)


def test_pymirrord_refuses_a_non_loopback_bind(tmp_path):
    done = subprocess.run([sys.executable, "-I", "-S", str(D153NEL / "pymirrord.py"), "--root", str(tmp_path),
                           "--port", "0", "--host", "0.0.0.0"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2 and "loopback only" in done.stderr


def _interpreters():
    found = [sys.executable]
    for name in ("python3.8", "python3.9", "python3.10", "python3.11", "python3.12", "python3.13"):
        path = shutil.which(name)
        if path and os.path.realpath(path) not in {os.path.realpath(p) for p in found}:
            found.append(path)
    return found


@pytest.mark.parametrize("python", _interpreters())
def test_pymirrord_serves_pages_files_and_misses(synthetic, tmp_path, python):
    mirror_dir, lock = synthetic
    root = unpack(pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("with__ghraw-1"), tmp_path / "root")
    daemon = Daemon(root, python)
    try:
        assert b'href="other-pkg/"' in urllib.request.urlopen(daemon.url("/simple/")).read()
        page = urllib.request.urlopen(daemon.url("/simple/Other_Pkg/")).read().decode()
        assert 'data-yanked="broken"' in page
        name = "d153probe-1.0-py3-none-any.whl"
        body = urllib.request.urlopen(daemon.url(f"/files/{name}")).read()
        assert hashlib.sha256(body).hexdigest() == lock["files"][name]["sha256"]
        head = urllib.request.urlopen(urllib.request.Request(daemon.url(f"/files/{name}"), method="HEAD"))
        assert int(head.headers["Content-Length"]) == len(body) and head.read() == b""
        pip_page = urllib.request.urlopen(daemon.url("/simple/pip/")).read().decode()
        assert "pip-99.0-py3-none-any.whl" in pip_page and 'data-requires-python="&gt;=3.9"' in pip_page
        for path in ("/simple/nope/", "/files/pip-99.0-py3-none-any.whl", "/files/../manifest.json", "/files/%2e%2e/manifest.json",
                     "/manifest.json", "/tls/leaf.key", "/ghraw/index.json", "/python/x"):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(daemon.url(path))
            assert error.value.code == 404, path
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(daemon.url("/simple/"), data=b"x", method="POST"))
        assert error.value.code == 405
    finally:
        daemon.stop()
    rows = daemon.rows()
    assert rows[0]["kind"] == "start" and rows[0]["tunnel_hosts"] == ["raw.githubusercontent.com"]
    assert any(r.get("path") == "/files/../manifest.json" and r.get("miss") for r in rows)


@pytest.mark.parametrize("python", _interpreters())
def test_pymirrord_replays_github_raw_through_connect(synthetic, tmp_path, python):
    mirror_dir, lock = synthetic
    root = unpack(pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("with__ghraw-1"), tmp_path / "root")
    daemon = Daemon(root, python)
    context = ssl.create_default_context(cafile=str(root / "tls" / "ca.pem"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": daemon.url("")}),
                                         urllib.request.HTTPSHandler(context=context))
    try:
        response = opener.open(GH_URL, timeout=20)
        assert response.status == 200
        assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert response.read() == (mirror_dir / "ghraw" / pm.ghraw_relpath(GH_URL)).read_bytes()
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(GH_404, timeout=20)
        assert error.value.code == 404 and error.value.read() == b"404: Not Found"
        # urllib sends the dot segments as written, urllib3 removes them first: both get the recording.
        assert opener.open(GH_DOTS, timeout=20).read() == b"sphinx>=1.8.1\n"
        assert opener.open(pm.normalize_url(GH_DOTS), timeout=20).read() == b"sphinx>=1.8.1\n"
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open("https://raw.githubusercontent.com/django/django/abc/unrecorded.txt", timeout=20)
        assert error.value.code == 404
        with pytest.raises(urllib.error.URLError) as error:
            opener.open("https://pypi.org/simple/", timeout=20)
        assert "403" in str(error.value)
        # A client that does not trust the throwaway CA gets no answer.
        strict = urllib.request.build_opener(urllib.request.ProxyHandler({"https": daemon.url("")}),
                                             urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        with pytest.raises(urllib.error.URLError):
            strict.open(GH_URL, timeout=20)
    finally:
        daemon.stop()
    rows = daemon.rows()
    replays = [(r["path"], r["status"]) for r in rows if r.get("kind") == "ghraw"]
    assert (GH_URL, 200) in replays and (GH_404, 404) in replays
    assert any(r.get("kind") == "ghraw" and r.get("miss") for r in rows)
    assert any(r.get("kind") == "tunnel" and r.get("status") == 403 for r in rows)


def test_pymirrord_without_ghraw_refuses_every_tunnel(synthetic, tmp_path):
    mirror_dir, _ = synthetic
    root = unpack(pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("plain__inst-2"), tmp_path / "root")
    daemon = Daemon(root)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": daemon.url("")}))
        with pytest.raises(urllib.error.URLError) as error:
            opener.open(GH_URL, timeout=20)
        assert "403" in str(error.value)
    finally:
        daemon.stop()


def _venv_python(tmp_path: Path) -> Path:
    target = tmp_path / "venv"
    done = subprocess.run([sys.executable, "-m", "venv", str(target)], capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip(f"no venv with pip here: {done.stderr[-200:]}")
    python = target / "bin" / "python"
    if subprocess.run([python, "-m", "pip", "--version"], capture_output=True).returncode != 0:
        pytest.skip("venv has no pip")
    return python


def test_real_pip_resolves_from_the_mirror_with_requires_python_and_hashes(synthetic, tmp_path):
    """pip picks 1.0 because the page says 2.0 needs Python < 3, checks the
    sha256 fragment, never fetches 2.0, and refuses a page whose hash lies."""
    mirror_dir, _ = synthetic
    python = _venv_python(tmp_path)
    root = unpack(pm.Mirror(mirror_dir, work_dir=tmp_path / "w").archive_for("plain__inst-2"), tmp_path / "root")
    daemon = Daemon(root)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "HTTP", "http", "NO_PROXY", "no_proxy"))}
    env.update(PIP_INDEX_URL=daemon.url("/simple"), PIP_NO_CACHE_DIR="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    try:
        done = subprocess.run([python, "-m", "pip", "download", "--no-deps", "-d", str(tmp_path / "dl"), "d153probe"],
                              capture_output=True, text=True, env=env, timeout=300)
        assert done.returncode == 0, done.stderr
        assert sorted(p.name for p in (tmp_path / "dl").iterdir()) == ["d153probe-1.0-py3-none-any.whl"]
        page = root / "simple" / "d153probe" / "index.html"
        page.write_text(re.sub(r"sha256=[0-9a-f]{64}", "sha256=" + "0" * 64, page.read_text()))
        done = subprocess.run([python, "-m", "pip", "download", "--no-deps", "-d", str(tmp_path / "dl2"), "d153probe"],
                              capture_output=True, text=True, env=env, timeout=300)
        assert done.returncode != 0 and "HASH" in (done.stdout + done.stderr).upper()
    finally:
        daemon.stop()
    fetched = [r["path"] for r in daemon.rows() if r.get("kind") == "files"]
    assert fetched and all("2.0" not in p for p in fetched)


# == the as of T index ==


def test_asof_index_filters_by_upload_time_and_checks_hashes(tmp_path):
    good = b"good wheel bytes"
    late = b"late wheel bytes"
    files = {"/f/pkg-1.0-py3-none-any.whl": good, "/f/pkg-2.0-py3-none-any.whl": late,
             "/f/pkg-1.1-py3-none-any.whl": b"tampered"}

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):  # noqa: N802
            port = self.server.server_address[1]
            if self.path == "/simple/pkg/":
                body = json.dumps({"name": "pkg", "files": [
                    {"filename": "pkg-1.0-py3-none-any.whl", "url": f"http://127.0.0.1:{port}/f/pkg-1.0-py3-none-any.whl",
                     "hashes": {"sha256": hashlib.sha256(good).hexdigest()}, "requires-python": ">=3.6",
                     "upload-time": "2026-07-22T13:16:11.000000Z", "size": len(good), "yanked": False},
                    {"filename": "pkg-1.1-py3-none-any.whl", "url": f"http://127.0.0.1:{port}/f/pkg-1.1-py3-none-any.whl",
                     "hashes": {"sha256": "0" * 64}, "upload-time": "2026-03-01T00:00:00Z", "size": 8},
                    {"filename": "pkg-2.0-py3-none-any.whl", "url": f"http://127.0.0.1:{port}/f/pkg-2.0-py3-none-any.whl",
                     "hashes": {"sha256": hashlib.sha256(late).hexdigest()},
                     "upload-time": "2026-07-22T13:16:12Z", "size": len(late)},
                ]}).encode()
            elif self.path in files:
                body = files[self.path]
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = HTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    log = tmp_path / "asof.log"
    server, _ = bml.start_asof(CUTOFF, tmp_path / "cache", log, upstream=f"http://127.0.0.1:{upstream.server_address[1]}/simple")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(f"{base}/t/inst.gold/simple/PKG/").read().decode()
        assert "pkg-1.0-py3-none-any.whl" in page and "pkg-2.0" not in page  # one second after T is out
        assert 'data-requires-python="&gt;=3.6"' in page
        assert urllib.request.urlopen(f"{base}/t/inst.gold/files/pkg-1.0-py3-none-any.whl").read() == good
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(f"{base}/t/inst.gold/files/pkg-1.1-py3-none-any.whl")
        assert error.value.code == 502  # sha256 mismatch from upstream
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(f"{base}/t/inst.gold/files/pkg-2.0-py3-none-any.whl")
        assert error.value.code == 404
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base}/simple/missing-project/")
    finally:
        server.shutdown()
        upstream.shutdown()
    rows = bml.read_log(log)
    assert bml.files_by_tag(rows) == {"inst.gold": {"pkg-1.0-py3-none-any.whl"}}
    meta = [json.loads(line) for line in (tmp_path / "cache" / "files.jsonl").read_text().splitlines()]
    assert [m["filename"] for m in meta] == ["pkg-1.0-py3-none-any.whl"]
    assert meta[0]["version"] == "1.0" and meta[0]["project"] == "pkg"


def test_asof_census_tunnels_and_logs_hosts(tmp_path):
    echo = socket.socket()
    echo.bind(("127.0.0.1", 0))
    echo.listen(1)

    def serve():
        conn, _ = echo.accept()
        conn.sendall(conn.recv(100).upper())
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    log = tmp_path / "census.log"
    server, _ = bml.start_asof(CUTOFF, tmp_path / "cache", log, census=True)
    try:
        with socket.create_connection(server.server_address) as sock:
            sock.sendall(f"CONNECT 127.0.0.1:{echo.getsockname()[1]} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            assert b" 200 " in sock.recv(200)
            sock.sendall(b"hello")
            assert sock.recv(10) == b"HELLO"
    finally:
        time.sleep(0.3)
        server.shutdown()
    tunnels = [r for r in bml.read_log(log) if r.get("kind") == "tunnel"]
    assert tunnels and tunnels[0]["target"].startswith("127.0.0.1:") and tunnels[0]["received"] == 5
    summary = bml.summarize_logs(log)
    assert list(summary["tunnels"]) == [tunnels[0]["target"]]


def test_fetch_takes_recorded_404s_and_requests_without_dot_segments(tmp_path, monkeypatch):
    """``fetch`` materializes the GitHub raw responses from the lock alone
    (interface I14): a recorded 404 is a response, and the path is the one
    urllib3 requested (dot segments removed)."""
    import argparse

    bodies = {pm.normalize_url(GH_URL): (200, b"asgiref\n"), pm.normalize_url(GH_404): (404, b"404: Not Found"),
              pm.normalize_url(GH_DOTS): (200, b"sphinx>=1.8.1\n")}
    seen = []

    class Response(io.BytesIO):
        status = 200

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        seen.append(url)
        status, body = bodies.get(url, (404, b"404: Not Found"))
        if status != 200:
            raise urllib.error.HTTPError(url, status, "Not Found", {}, io.BytesIO(body))
        return Response(body)

    monkeypatch.setattr(bml.urllib.request, "urlopen", fake_urlopen)
    ghraw = {url: {"status": status, "content_type": "text/plain; charset=utf-8",
                   "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
             for url, (status, body) in zip((GH_URL, GH_404, GH_DOTS), bodies.values())}
    lock_path = tmp_path / "verify-mirror.lock"
    lock_path.write_text(json.dumps({"files": {}, "ghraw": ghraw, "python_downloads": {}}))
    out = tmp_path / "mirror"
    args = argparse.Namespace(lock=str(lock_path), out=str(out), asof_cache=None, ghraw=None)
    assert bml.cmd_fetch(args) == 0
    assert (out / "ghraw" / pm.ghraw_relpath(GH_404)).read_bytes() == b"404: Not Found"
    assert (out / "ghraw" / pm.ghraw_relpath(GH_DOTS)).read_bytes() == b"sphinx>=1.8.1\n"
    assert seen and not any("/../" in url for url in seen)
    # A status other than the recorded one is a problem, not a mirror file.
    ghraw[GH_URL]["status"] = 404
    lock_path.write_text(json.dumps({"files": {}, "ghraw": ghraw, "python_downloads": {}}))
    shutil.rmtree(out)
    assert bml.cmd_fetch(argparse.Namespace(lock=str(lock_path), out=str(out), asof_cache=None, ghraw=None)) == 1
    assert not (out / "ghraw" / pm.ghraw_relpath(GH_URL)).exists()


def test_version_of_filenames():
    assert bml.version_of("setuptools_scm-8.1.0-py3-none-any.whl") == "8.1.0"
    assert bml.version_of("oldest-supported-numpy-2023.12.21.tar.gz") == "2023.12.21"
    assert bml.version_of("numpy-1.19.3-cp39-cp39-manylinux2010_x86_64.whl") == "1.19.3"
    assert bml.version_of("x.txt") is None


# == the lock against the task tar ==


def test_lock_is_sound_for_all_500(lock, splits, tasks):
    pm.check_lock(lock)
    assert bml.check_lock(lock, splits, tasks) == []
    assert set(lock["instances"]) == set(splits["datasets"]["full"]["ids"]) and len(lock["instances"]) == 500
    assert lock["cutoff"] == CUTOFF and lock["format"] == 1


def test_parser_header_and_install_commands_come_from_test_sh(lock, tasks):
    for iid, task in tasks.items():
        steps = bml.test_sh_steps(task["test_sh"])
        assert steps["parser_header"] == bml.PARSER_HEADER, iid
        assert lock["instances"][iid]["install"] == steps["install"], iid
    counts = {}
    for entry in lock["instances"].values():
        counts[entry["install"]] = counts.get(entry["install"], 0) + 1
    assert counts == {"python -m pip install -e .": 390, None: 32, "python -m pip install -e .[test]": 44,
                      "python -m pip install -e .[test] --verbose": 22, "python -m pip install .": 8,
                      "python setup.py install": 2, "python -m pip install -e .[dev]": 2}


def test_ghraw_recount_is_exact(lock, tasks):
    """swebench 4.0.3 make_test_spec fetches for 298 of 500 instances, and
    every URL names the instance's repository at its environment setup
    commit."""
    with_ghraw = {iid: e for iid, e in lock["instances"].items() if e["ghraw"]}
    assert len(with_ghraw) == 298
    repos = {}
    for iid, entry in with_ghraw.items():
        repos[entry["repo"]] = repos.get(entry["repo"], 0) + 1
        config = tasks[iid]["config"]
        commit = config.get("environment_setup_commit") or config["base_commit"]
        for url in entry["ghraw"]:
            assert url.startswith(f"https://raw.githubusercontent.com/{entry['repo']}/{commit}/"), (iid, url)
        assert lock["ghraw"][entry["ghraw"][-1]]["status"] == 200 or len(entry["ghraw"]) > 1, iid
    assert repos == GHRAW_REPOS
    assert all(not e["ghraw"] for e in lock["instances"].values() if e["repo"] not in GHRAW_REPOS)
    statuses = [item["status"] for item in lock["ghraw"].values()]
    assert len(lock["ghraw"]) == 44 and statuses.count(404) == 2
    assert {item["content_type"] for item in lock["ghraw"].values()} == {"text/plain; charset=utf-8"}
    assert set(lock["non_index_hosts"]) == {"raw.githubusercontent.com"}
    assert lock["non_index_hosts"]["raw.githubusercontent.com"]["instances"] == 298


def test_index_only_pages(lock):
    """pip's version check reads the pip page and uv's parser resolution
    reads one page it never downloads from; both are served as pages."""
    assert set(lock["index_only"]) == {"pip", "fastspec"}
    assert lock["index_only"]["fastspec"]["requested_by"] == "parser"
    names = {f["filename"] for item in lock["index_only"].values() for f in item["files"]}
    assert not names & set(lock["files"])


def test_parser_closure_is_the_cp311_resolution_at_t(lock):
    parser = lock["parser"]
    assert parser["requirements"] == ["swebench==4.0.3", "datasets==2.16.1", "fastcore<1.11"]
    assert parser["uv"] == "0.7.13" and all(run["rc"] == 0 for run in parser["runs"])
    assert len({run["files"] for run in parser["runs"]}) == 1  # the same closure for every 3.11 interpreter
    for name in parser["files"]:
        assert name.endswith(".whl"), name
        tags = name[:-4].split("-")[-3:]
        assert tags[0] in ("py3", "py2.py3", "cp311", "cp38", "cp39", "py311") or tags[1] == "abi3", name
        assert tags[2] == "any" or "x86_64" in tags[2], name
    for entry in lock["instances"].values():
        assert entry["parser"] is True and not set(parser["files"]) & set(entry["files"]) - set(entry["build"]["files"])


def test_every_file_is_from_pypi_at_or_before_t(lock):
    cutoff = bml.parse_time(CUTOFF)
    for name, item in lock["files"].items():
        assert item["url"].startswith("https://files.pythonhosted.org/"), name
        assert bml.parse_time(item["upload_time"]) <= cutoff, name
        assert re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) and item["size"] > 0
        assert item["url"].rsplit("/", 1)[-1] == name


def test_build_modes_follow_the_testbed_trees(lock):
    modes = {}
    for iid, entry in lock["instances"].items():
        build = entry["build"]
        modes[build["mode"]] = modes.get(build["mode"], 0) + 1
        if build["mode"] == "isolated":
            assert build["files"], iid
            projects = {pm.normalize(lock["files"][n]["project"]) for n in build["files"]}
            assert projects & {"setuptools", "flit-core"}, (iid, projects)
        if entry["install"] is None:
            assert build["mode"] == "none" and not build["files"]
    assert modes["none"] == 32
    gold = lock["instances"]["pylint-dev__pylint-4661"]["gold_requires"]
    assert gold and gold["needed"] and any(n.startswith("appdirs-") for n in gold["files"])


def test_stratified_sample_is_deterministic_and_covers(lock, splits):
    allowed = set(json.loads((ASSETS / "network-grade-allowed.json").read_text())["ids"])
    sample = bml.stratified_sample(lock, splits, allowed)
    assert sample == bml.stratified_sample(lock, splits, allowed)
    assert len(sample) == 30 and len(set(sample)) == 30
    heldout = set(splits["datasets"]["heldout"]["ids"])
    assert set(sample) <= heldout and not set(sample) & allowed
    repos = {lock["instances"][i]["repo"] for i in sample}
    assert repos == {lock["instances"][i]["repo"] for i in heldout - allowed}
    modes = {lock["instances"][i]["build"]["mode"] for i in sample}
    assert modes == {"isolated", "legacy", "none"}
    assert {bool(lock["instances"][i]["ghraw"]) for i in sample} == {True, False}


# == the acceptance summary ==


def test_accept_summary_flags_differences_gaps_and_hosts():
    lock = {"parser": {"files": ["p.whl"]}, "non_index_hosts": {"raw.githubusercontent.com": {}},
            "instances": {i: {"files": ["b.whl"], "parser": True, "ghraw": []} for i in "abcdeg"}}
    lock["instances"]["a"]["ghraw"] = ["https://raw.githubusercontent.com/x"]

    def run(reward, files=(), tunnels=None, misses=(), apply_rc=0):
        return {"reward": reward, "apply_rc": apply_rc,
                "log": {"files": list(files), "tunnels": tunnels or {}, "misses": list(misses)}}

    results = {
        # a: equal, the verifier reached GitHub raw (explained by the lock)
        "a|online|gold": run(1.0, ["p.whl", "b.whl"], {"raw.githubusercontent.com:443": 1}),
        "a|online|empty": run(0.0, ["p.whl"]), "a|offline|gold": run(1.0), "a|offline|empty": run(0.0),
        # b: offline differs and online fetched a file the lock lacks: a mirror defect
        "b|online|gold": run(1.0, ["p.whl", "x.whl"]), "b|online|empty": run(0.0),
        "b|offline|gold": run(0.0, misses=[{"path": "/simple/x/"}]), "b|offline|empty": run(0.0),
        "b|public-mirror|gold": run(0.0), "b|public-mirror|empty": run(0.0),
        # c: on the public verify list; its tests reach a host
        "c|online|gold": run(1.0, [], {"example.org:443": 1}), "c|online|empty": run(0.0),
        "c|offline|gold": run(0.0), "c|offline|empty": run(0.0),
        "c|public-mirror|gold": run(1.0), "c|public-mirror|empty": run(0.0),
        # d: not on the list, its tests need the network, public plus mirror is equal
        "d|online|gold": run(1.0, [], {"example.net:443": 2}), "d|online|empty": run(0.0),
        "d|offline|gold": run(0.0), "d|offline|empty": run(0.0),
        "d|public-mirror|gold": run(1.0), "d|public-mirror|empty": run(0.0),
        # e: equal although its tests reached a host (the traffic changed nothing)
        "e|online|gold": run(1.0, [], {"example.com:443": 1}), "e|online|empty": run(0.0),
        "e|offline|gold": run(1.0), "e|offline|empty": run(0.0),
    }
    for i in "abcd":  # GitHub raw and differing instances also get plain online runs
        results[f"{i}|plain-online|gold"] = run(1.0)
        results[f"{i}|plain-online|empty"] = run(0.0)
    totals = bml.accept_summary(results, list("abcde"), lock, {"c"})["totals"]
    assert totals["equal"] == 2 and totals["complete"]
    assert totals["mirror_defects"] == ["b"] and totals["lock_gaps"] == [{"instance": "b", "label": "gold", "files": ["x.whl"]}]
    assert totals["expected_differ"] == ["c"] and totals["needs_public_verify"] == ["d"]
    assert totals["outside_allowed_set"] == ["d"]
    assert totals["hosts"] == {"raw.githubusercontent.com": ["a"]}
    assert totals["unexplained_hosts"] == {} and set(totals["test_hosts"]) == {"example.org", "example.net", "example.com"}
    assert not totals["ok"]
    good = bml.accept_summary(results, list("acde"), lock, {"c"})["totals"]
    assert good["ok"] and good["outside_allowed_set"] == ["d"]
    # d without the public plus mirror runs is unfinished, not passed
    partial = {k: v for k, v in results.items() if not k.startswith("d|public")}
    assert bml.accept_summary(partial, ["d"], lock, set())["totals"]["missing"] == ["d"]
    # f: the census variables broke a proxy test online; plain online equals offline
    results.update({"f|online|gold": run(0.0), "f|online|empty": run(0.0), "f|offline|gold": run(1.0),
                    "f|offline|empty": run(0.0), "f|public-mirror|gold": run(1.0), "f|public-mirror|empty": run(0.0),
                    "f|plain-online|gold": run(1.0), "f|plain-online|empty": run(0.0)})
    lock["instances"]["f"] = {"files": [], "parser": True, "ghraw": []}
    fx = bml.accept_summary(results, ["f"], lock, set())["totals"]
    assert fx["census_artifacts"] == ["f"] and fx["ok"] and not fx["needs_public_verify"] and fx["equal"] == 1
    # g: GitHub raw variables offline broke a test, census online (proxy too)
    # hid it, the plain run shows it: a defect, not equal.
    lock["instances"]["g"]["ghraw"] = ["https://raw.githubusercontent.com/x"]
    results.update({"g|online|gold": run(0.0), "g|online|empty": run(0.0), "g|offline|gold": run(0.0),
                    "g|offline|empty": run(0.0), "g|plain-online|gold": run(1.0), "g|plain-online|empty": run(0.0),
                    "g|public-mirror|gold": run(0.0), "g|public-mirror|empty": run(0.0)})
    gx = bml.accept_summary(results, ["g"], lock, set())["totals"]
    assert gx["mirror_defects"] == ["g"] and not gx["ok"] and gx["plain_checked"] == 1
    # a gold patch that did not apply is not evidence
    results["a|offline|gold"]["apply_rc"] = 128
    assert bml.accept_summary(results, ["a"], lock, set())["totals"]["missing"] == ["a"]
    # plain http hosts reached through the census proxy count like tunnels
    results["a|offline|gold"]["apply_rc"] = 0
    results["e|online|gold"]["log"]["forwards"] = {"www.example.edu:80": 2}
    hx = bml.accept_summary(results, ["a", "e"], lock, set())["totals"]
    assert hx["test_hosts"]["www.example.edu"] == ["e"] and hx["unexplained_hosts"] == {}
    # the same plain http host on an instance that differs for no reason
    # (b, a mirror defect) is unexplained
    results["b|online|gold"]["log"]["forwards"] = {"www.example.edu:80": 1}
    bx = bml.accept_summary(results, ["b"], lock, set())["totals"]
    assert bx["unexplained_hosts"] == {"www.example.edu": ["b"]} and not bx["ok"]
    # h: a GitHub raw instance on the public list whose tests need https
    # (matplotlib 20488): offline its tests' tunnels are refused by the
    # loopback server; that is the test host, not a mirror miss.
    lock["instances"]["h"] = {"files": [], "parser": True, "ghraw": ["https://raw.githubusercontent.com/x"]}
    refused = [{"kind": "tunnel", "method": "CONNECT", "path": "example.org:443", "status": 403}]
    results.update({"h|online|gold": run(1.0, [], {"example.org:443": 1, "raw.githubusercontent.com:443": 1}),
                    "h|online|empty": run(0.0), "h|offline|gold": run(0.0, misses=refused),
                    "h|offline|empty": run(0.0, misses=refused), "h|plain-online|gold": run(1.0),
                    "h|plain-online|empty": run(0.0), "h|public-mirror|gold": run(1.0),
                    "h|public-mirror|empty": run(0.0)})
    hx = bml.accept_summary(results, ["h"], lock, {"h"})["totals"]
    assert hx["expected_differ"] == ["h"] and not hx["mirror_defects"] and hx["ok"] and not hx["offline_misses"]
    assert hx["test_hosts"] == {"example.org": ["h"]} and hx["hosts"] == {"raw.githubusercontent.com": ["h"]}
    # a refused tunnel to the verifier's own host is a mirror miss
    results["h|offline|gold"]["log"]["misses"] = [dict(refused[0], path="raw.githubusercontent.com:443")]
    assert bml.accept_summary(results, ["h"], lock, {"h"})["totals"]["mirror_defects"] == ["h"]


def test_lock_disclosures_match_the_builder(lock):
    """The lock carries the builder's disclosure text (for WP15); the pip
    page is served as an index only page, so pip's version check finds it."""
    assert lock["disclosures"] == bml.DISCLOSURES
    assert "pip" in lock["index_only"] and "finds no pip page" not in " ".join(lock["disclosures"])
    assert any("public verify sandbox gets none" in d for d in lock["disclosures"])


def test_gold_patch_is_the_canonical_one(tasks, tmp_path):
    """solve.sh loses the last blank context line of some gold patches;
    the acceptance uses config.json's patch, which git apply takes."""
    lossy = 0
    for iid, task in tasks.items():
        match = re.search(r"<< '__SOLUTION__'\n(.*?)\n__SOLUTION__", tarfile.open(TASKS).extractfile(
            f"{iid}/solution/solve.sh").read().decode(), re.S) if iid == "django__django-11880" else None
        if match:
            lossy += match.group(1) + "\n" != task["config"]["patch"]
    assert lossy == 1
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "config.json").write_text(json.dumps(tasks["django__django-11880"]["config"]))
    assert bml.gold_patch(tmp_path).endswith("         return result\n \n")


def test_rig_acceptance_results():
    paths = [p for p in os.environ.get("D153_WP5_ACCEPT", "").split(os.pathsep) if p]
    if not paths:
        pytest.skip("set D153_WP5_ACCEPT to the rig-accept summary.json files")
    instances = 0
    for path in paths:
        totals = json.loads(Path(path).read_text())["totals"]
        assert totals["complete"] and totals["ok"], (path, totals["mirror_defects"], totals["lock_gaps"],
                                                     totals["unexplained_hosts"], totals["missing"])
        assert not totals["mirror_defects"] and not totals["lock_gaps"]
        instances += totals["instances"]
    assert instances >= 80


def test_rig_envcheck_results():
    path = os.environ.get("D153_WP5_ENVCHECK")
    if not path:
        pytest.skip("set D153_WP5_ENVCHECK to the envcheck.json of the rig")
    report = json.loads(Path(path).read_text())
    assert report["ok"] and len(report["classes"]) == 10
    for name, item in report["classes"].items():
        assert item["checks"]["network"].startswith("blocked"), name
        assert item["checks"]["positive"]["ok"], name
    assert any("uv_parser" in item["checks"] and item["checks"]["uv_parser"]["ok"] for item in report["classes"].values())


# == recorded web replay (decision 13) ==

WEB = ROOT / "environment" / "web-replay"
WEB_DAEMON = WEB / "webreplayd.py"
WEB_IDS = {"sphinx-doc__sphinx-7985", "sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-8269",
           "sphinx-doc__sphinx-8475"}


class _Upstream(BaseHTTPRequestHandler):
    """A fake site: gzip page with a cookie, redirects, a 404, a chunked
    body, a counter and a HEAD that differs from GET."""

    protocol_version = "HTTP/1.1"
    counter = 0

    def log_message(self, *args):
        pass

    def _reply(self, status, headers, body=b"", chunked=False):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if self.command != "HEAD":
                for piece in (body[:3], body[3:]):
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        if self.path == "/redirect":
            return self._reply(302, [("Location", "/page")])
        return self.do_GET()

    def do_GET(self):
        import gzip

        if self.path == "/page":
            return self._reply(200, [("Content-Type", "text/html"), ("Content-Encoding", "gzip"),
                                     ("Set-Cookie", "k=v; Path=/")], gzip.compress(b"<a id='top'>page</a>", mtime=0))
        if self.path == "/redirect":
            return self._reply(302, [("Location", "/page")])
        if self.path == "/chunked":
            return self._reply(200, [("Content-Type", "text/plain")], b"chunked body", chunked=True)
        if self.path == "/count":
            type(self).counter += 1
            return self._reply(200, [("Content-Type", "text/plain")], str(type(self).counter).encode())
        if self.path.startswith("/x"):  # the plain site
            return self._reply(301, [("Location", self.headers.get("X-Next", "https://site.test/page"))])
        return self._reply(404, [("Content-Type", "text/plain")], b"no such page")


def _upstreams(tmp_path):
    from http.server import ThreadingHTTPServer

    material = pm.make_tls(["site.test"])
    for name, data in material.items():
        (tmp_path / f"up-{name}").write_bytes(data)
    _Upstream.counter = 0
    secure = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "up-leaf.pem", tmp_path / "up-leaf.key")
    secure.socket = context.wrap_socket(secure.socket, server_side=True)
    plain = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    for server in (secure, plain):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return secure, plain, tmp_path / "up-ca.pem"


class WebDaemon:
    """webreplayd under ``python -I -S`` on a free loopback port."""

    def __init__(self, script: Path, mode: str, root: Path, *extra: str) -> None:
        self.port = free_port()
        self.log = root.parent / f"webreplayd-{mode}-{self.port}.log"
        self.proc = subprocess.Popen([sys.executable, "-I", "-S", str(script), mode, "--root", str(root),
                                      "--port", str(self.port), *extra], stderr=open(self.log, "w"))
        deadline = time.time() + 60
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}{pm.WEB_REPLAY_READY}", timeout=2).read()
                break
            except OSError:
                if self.proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError(self.log.read_text())
                time.sleep(0.1)

    def opener(self, ca: Path):
        context = ssl.create_default_context(cafile=str(ca))
        proxy = f"http://127.0.0.1:{self.port}"
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}),
                                           urllib.request.HTTPSHandler(context=context))

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=10)


def _fetch(opener, url, method="GET", headers=None):
    request = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, dict(response.headers), response.read(), response.url
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read(), url


def _session(opener, site, plain):
    """The same client requests, in the same order, against a recorder or a replay."""
    return [
        _fetch(opener, f"https://site.test:{site}/page"),
        _fetch(opener, f"https://site.test:{site}/page"),
        _fetch(opener, f"https://site.test:{site}/redirect", "HEAD"),
        _fetch(opener, f"https://site.test:{site}/missing"),
        _fetch(opener, f"https://site.test:{site}/chunked"),
        _fetch(opener, f"https://site.test:{site}/count"),
        _fetch(opener, f"https://site.test:{site}/count"),
        _fetch(opener, f"http://plain.test:{plain}/x?q=1", headers={"X-Next": f"https://site.test:{site}/page"}),
    ]


def test_webreplayd_record_then_replay_round_trip(tmp_path):
    """The recorder relays and records (TLS to the real host verified, its
    own CA towards the client, gzip and chunked bodies, redirects, a 404,
    a changing body, plain HTTP in absolute form); the assembled archive
    replayed by ``serve`` gives the client the same answers in the same
    order, repeats the last answer when the recorded ones run out, and
    answers everything else with the fixed error."""
    secure, plain, upstream_ca = _upstreams(tmp_path)
    site, plain_port = secure.server_address[1], plain.server_address[1]
    record_dir = tmp_path / "record"
    record_dir.mkdir()
    for path in (WEB_DAEMON, D153NEL / "pymirror.py"):
        shutil.copy(path, record_dir / path.name)
    recorder = WebDaemon(record_dir / "webreplayd.py", "record", record_dir, "--upstream-ca", str(upstream_ca),
                         "--resolve", f"site.test:{site}:127.0.0.1", "--resolve", f"plain.test:{plain_port}:127.0.0.1")
    try:
        opener = recorder.opener(record_dir / "tls" / "ca.pem")
        online = _session(opener, site, plain_port)
        with pytest.raises(urllib.error.URLError) as refused:  # no such host: the recorder's CONNECT fails
            opener.open("https://unknown.invalid/", timeout=20)
        assert "502" in str(refused.value)
        strict = recorder.opener(upstream_ca)  # a client that does not trust the recorder's CA
        with pytest.raises(urllib.error.URLError):
            strict.open(f"https://site.test:{site}/page", timeout=20)
    finally:
        recorder.stop()
        secure.shutdown()
        plain.shutdown()
    assert [r[0] for r in online] == [200, 200, 200, 404, 200, 200, 200, 200]
    assert online[0][1]["Content-Encoding"] == "gzip" and online[0][3].endswith("/page")
    assert online[5][2] == b"1" and online[6][2] == b"2" and online[4][2] == b"chunked body"
    assert not (record_dir / "tls" / "ca.key").exists() and b"PRIVATE" not in (record_dir / "tls" / "ca.pem").read_bytes()
    rows = bml.read_recording(record_dir / "exchanges.jsonl")
    assert {r.get("kind") for r in rows} == {"exchange", "connect"}
    assert any(r["method"] == "HEAD" and r["status"] == 302 for r in rows if r.get("kind") == "exchange")
    doc = pm.check_web_replay(bml.web_assemble_doc("plain__inst-2", {"gold": rows}, "2026-10-05T00:00:00Z"),
                              "plain__inst-2")
    assert doc["tunnels"] == [f"site.test:{site}"] and doc["plain"] == [f"plain.test:{plain_port}"]
    assert [f["kind"] for f in doc["recorded"]["not_replayed"]] == ["connect"]
    count = next(e for e in doc["exchanges"] if e["url"].endswith("/count"))
    assert [base64.b64decode(r["body_b64"]) for r in count["responses"]] == [b"1", b"2"]

    replay_dir = tmp_path / "replay"
    (replay_dir / "tls").mkdir(parents=True)
    shutil.copy(WEB_DAEMON, replay_dir / "webreplayd.py")
    (replay_dir / "exchanges.json").write_text(json.dumps(doc))
    material = pm.make_tls(["site.test"], label="web replay")
    for name, data in material.items():
        (replay_dir / "tls" / name).write_bytes(data)
    server = WebDaemon(replay_dir / "webreplayd.py", "serve", replay_dir)
    try:
        opener = server.opener(replay_dir / "tls" / "ca.pem")
        replayed = _session(opener, site, plain_port)
        third = _fetch(opener, f"https://site.test:{site}/count")
        miss = _fetch(opener, f"https://site.test:{site}/unrecorded")
        plain_miss = _fetch(opener, f"http://plain.test:{plain_port}/nope")
        with pytest.raises(urllib.error.URLError) as tunnel:
            opener.open("https://other.test/", timeout=20)
        post = _fetch(opener, f"https://site.test:{site}/page", "POST")
    finally:
        server.stop()
    for got, want in zip(replayed, online):
        assert got[0] == want[0] and got[2] == want[2] and got[3] == want[3]
        for key in ("Content-Type", "Content-Encoding", "Location", "Set-Cookie"):
            assert got[1].get(key) == want[1].get(key), key
    assert third[2] == b"2"
    for status, headers, body, _ in (miss, plain_miss, post):
        assert status == 502 and headers["X-D153-Web-Replay"] == "miss"
        assert body == b"d153 web replay: this request is not in the recording\n"
    assert "502" in str(tunnel.value)
    log = server.rows()
    assert log[0]["kind"] == "start" and log[0]["mode"] == "serve" and log[0]["tunnels"] == [f"site.test:{site}"]
    misses = [(r["kind"], r.get("url") or r.get("target")) for r in log if r.get("miss")]
    assert ("miss", f"https://site.test:{site}/unrecorded") in misses and ("tunnel", "other.test:443") in misses
    assert ("miss", f"http://plain.test:{plain_port}/nope") in misses
    assert not any(r.get("kind") == "replay" and r.get("miss") for r in log)


def test_webreplayd_uses_only_the_standard_library_and_binds_loopback(tmp_path):
    tree = ast.parse(WEB_DAEMON.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:
        pytest.skip("Python without sys.stdlib_module_names")
    assert names - set(stdlib) <= {"__future__", "pymirror"}, names - set(stdlib)
    done = subprocess.run([sys.executable, "-I", "-S", str(WEB_DAEMON), "serve", "--root", str(tmp_path), "--port", "0",
                           "--host", "0.0.0.0"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2 and "loopback only" in done.stderr


def _web_dir(tmp_path, instance="plain__inst-2", hosts=("site.test:443",)):
    """A web replay directory with one recorded instance."""
    web = tmp_path / "web"
    web.mkdir(parents=True)
    shutil.copy(WEB_DAEMON, web / "webreplayd.py")
    body = b"<html>ok</html>"
    doc = {"format": 1, "kind": "d153-web-replay", "instance_id": instance, "recorded": {"at": "t"},
           "tunnels": list(hosts), "plain": [],
           "exchanges": [{"method": "GET", "url": f"https://{hosts[0].split(':')[0]}/page", "responses": [
               {"status": 200, "reason": "OK", "headers": [["Content-Type", "text/html"]],
                "body_b64": base64.b64encode(body).decode(), "body_sha256": hashlib.sha256(body).hexdigest()}]}]}
    (web / f"{instance}.json").write_text(json.dumps(doc))
    (web / "index.json").write_text(json.dumps(bml.web_index(web, [instance])))
    return web


def test_web_replay_enters_the_archive_and_the_verify_env(synthetic, tmp_path):
    mirror_dir, _ = synthetic
    web = _web_dir(tmp_path)
    plain = pm.Mirror(mirror_dir, work_dir=tmp_path / "judge")
    assert plain.web_replay_for("plain__inst-2") is None and plain.services(24690, "plain__inst-2") == []
    with tarfile.open(plain.archive_for("plain__inst-2")) as tar:
        assert not any(n.startswith("webreplay") for n in tar.getnames())
    mirror = pm.Mirror(mirror_dir, work_dir=tmp_path / "dev", web_replay_dir=web)
    archive = mirror.archive_for("plain__inst-2")
    assert archive.name == "plain__inst-2.webreplay.tar"
    with tarfile.open(archive) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert tar.extractfile("webreplay/exchanges.json").read() == (web / "plain__inst-2.json").read_bytes()
        assert tar.extractfile("webreplay/webreplayd.py").read() == WEB_DAEMON.read_bytes()
        manifest = json.loads(tar.extractfile("manifest.json").read())
    assert members["webreplay/tls/leaf.key"].mode == 0o600 and "webreplay/tls/ca.pem" in members
    assert manifest["web_replay"]["sha256"] == hashlib.sha256((web / "plain__inst-2.json").read_bytes()).hexdigest()
    env = mirror.verify_env(24690, "plain__inst-2", network="none")
    ca = f"{pm.REMOTE_ROOT}/webreplay/tls/ca.pem"
    assert env == {"PIP_INDEX_URL": "http://127.0.0.1:24690/simple", "UV_DEFAULT_INDEX": "http://127.0.0.1:24690/simple",
                   "UV_PYTHON_INSTALL_MIRROR": "http://127.0.0.1:24690/python",
                   **pm.web_replay_env(24691, ca)}
    assert env["HTTP_PROXY"] == env["HTTPS_PROXY"] == "http://127.0.0.1:24691" and env["SSL_CERT_FILE"] == ca
    assert "HTTPS_PROXY" not in mirror.verify_env(24690, "plain__inst-2", network="public")
    # A GitHub raw instance without a recording keeps the GitHub raw replay.
    assert mirror.verify_env(24690, "with__ghraw-1")["HTTPS_PROXY"] == "http://127.0.0.1:24690"
    services = mirror.services(24690, "plain__inst-2", network="none")
    assert services == [{"name": "webreplayd", "port": 24691, "ready_path": "/__d153/ready", "argv": [
        pm.SANDBOX_PYTHON, "-I", "-S", f"{pm.REMOTE_ROOT}/webreplay/webreplayd.py", "serve", "--root",
        f"{pm.REMOTE_ROOT}/webreplay", "--port", "24691"]}]
    assert mirror.services(24690, "plain__inst-2", network="public") == []
    assert mirror.services(24690, "with__ghraw-1", network="none") == []
    # The unpacked archive serves under -I -S exactly as the backend starts it.
    root = unpack(archive, tmp_path / "root")
    server = WebDaemon(root / "webreplay" / "webreplayd.py", "serve", root / "webreplay")
    try:
        status, _, body, _ = _fetch(server.opener(root / "webreplay" / "tls" / "ca.pem"), "https://site.test/page")
    finally:
        server.stop()
    assert (status, body) == (200, b"<html>ok</html>")


def test_web_replay_fails_closed(synthetic, tmp_path):
    mirror_dir, _ = synthetic
    with pytest.raises(pm.MirrorError, match="no web replay index"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w", web_replay_dir=tmp_path / "missing")
    web = _web_dir(tmp_path)
    recording = web / "plain__inst-2.json"
    recording.write_bytes(recording.read_bytes() + b" ")
    with pytest.raises(pm.MirrorError, match="does not match its index"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w2", web_replay_dir=web).archive_for("plain__inst-2")
    with pytest.raises(pm.MirrorError, match="not in the verify mirror lock"):
        pm.Mirror(mirror_dir, work_dir=tmp_path / "w3", web_replay_dir=_web_dir(tmp_path / "b")).archive_for("x__y-1")
    doc = json.loads((_web_dir(tmp_path / "c") / "plain__inst-2.json").read_text())
    for broken in ({**doc, "tunnels": ["Site.Test:443"]}, {**doc, "format": 2},
                   {**doc, "exchanges": doc["exchanges"] * 2},
                   {**doc, "exchanges": [{**doc["exchanges"][0], "url": "https://elsewhere.test/page"}]}):
        with pytest.raises(pm.MirrorError):
            pm.check_web_replay(broken)
    bad = json.loads(json.dumps(doc))
    bad["exchanges"][0]["responses"][0]["body_sha256"] = "0" * 64
    with pytest.raises(pm.MirrorError, match="sha256"):
        pm.check_web_replay(bad)
    with pytest.raises(pm.MirrorError):
        pm.verify_env(24690, "plain__inst-2", web_replay_dir=str(tmp_path / "c" / "web"))


def test_web_assemble_doc_merges_runs_in_order():
    def row(seq, url, body, status=200, method="GET"):
        return {"seq": seq, "kind": "exchange", "scheme": url.split(":")[0], "host": "h.test",
                "port": 443 if url.startswith("https") else 80, "method": method, "url": url, "status": status,
                "reason": "OK", "headers": [["X", body]], "body_b64": base64.b64encode(body.encode()).decode(),
                "body_sha256": hashlib.sha256(body.encode()).hexdigest()}

    gold = [row(2, "https://h.test/a", "a2"), row(1, "https://h.test/a", "a1"), row(3, "http://h.test/b", "b1")]
    empty = [row(1, "https://h.test/a", "e1"), row(2, "https://h.test/a", "e2"), row(3, "https://h.test/a", "e3"),
             row(4, "https://h.test/c", "c1", method="HEAD"),
             {"seq": 5, "kind": "connect", "host": "gone.test", "port": 443, "error": "gaierror"}]
    doc = bml.web_assemble_doc("i", {"empty": empty, "gold": gold}, "t")
    table = {(e["method"], e["url"]): [r["source"] for r in e["responses"]] for e in doc["exchanges"]}
    assert table == {("GET", "https://h.test/a"): ["gold#0", "gold#1", "empty#2"], ("GET", "http://h.test/b"): ["gold#0"],
                     ("HEAD", "https://h.test/c"): ["empty#0"]}
    first = next(e for e in doc["exchanges"] if e["url"] == "https://h.test/a")["responses"][0]
    assert base64.b64decode(first["body_b64"]) == b"a1"
    assert doc["tunnels"] == ["h.test:443"] and doc["plain"] == ["h.test:80"]
    assert doc["recorded"]["exchanges"] == {"gold": 3, "empty": 4} and doc["recorded"]["labels"] == ["gold", "empty"]
    assert doc["recorded"]["not_replayed"][0]["host"] == "gone.test"
    pm.check_web_replay(doc)


def test_test_statuses_from_pytest_output():
    log = "\n".join([
        "tests/test_build_linkcheck.py::test_defaults PASSED                     [ 10%]",
        "\x1b[32mPASSED\x1b[0m tests/test_build_linkcheck.py::test_defaults",
        "FAILED tests/test_build_linkcheck.py::test_anchors_ignored - AssertionError: x",
        "ERROR tests/test_build_linkcheck.py::test_auth",
        "SKIPPED [1] tests/test_x.py:3: no",
        "+ git checkout abc tests/test_build_linkcheck.py",
    ])
    assert bml.test_statuses(log) == {"tests/test_build_linkcheck.py::test_defaults": "PASSED",
                                      "tests/test_build_linkcheck.py::test_anchors_ignored": "FAILED",
                                      "tests/test_build_linkcheck.py::test_auth": "ERROR"}


def test_web_acceptance_needs_every_condition():
    tests_gold = {"t::a": "PASSED", "t::b": "PASSED"}
    tests_empty = {"t::a": "FAILED", "t::b": "PASSED"}
    status = {"FAIL_TO_PASS": {"success": ["t::a"], "failure": []}}

    def phase(network, gold=1.0, empty=0.0, tg=tests_gold, te=tests_empty, misses=()):
        return {"i": {"gold": {"reward": gold, "network": network, "tests": dict(tg), "tests_status": status,
                               "replay_misses": list(misses)},
                      "empty": {"reward": empty, "network": network, "tests": dict(te), "tests_status": status}}}

    good = {"online": phase("public"), "record": phase("public"), "replay": phase("none")}
    result = bml.web_acceptance(good, ["i"])
    assert result["accepted"] == ["i"] and result["instances"]["i"]["ok"]
    assert result["instances"]["i"]["tests"]["gold"] == tests_gold
    for broken, check in (
        ({**good, "replay": phase("none", tg={"t::a": "FAILED", "t::b": "PASSED"}, gold=0.0)}, "replay_gold_1_empty_0"),
        ({**good, "replay": phase("none", te={"t::a": "FAILED", "t::b": "FAILED"})}, "replay_tests_equal_online"),
        ({**good, "online": phase("public", gold=0.0)}, "online_gold_1_empty_0"),
        ({**good, "replay": phase("public")}, "networks"),
        ({**good, "replay": phase("none", misses=["GET https://x/"])}, "replay_misses_none"),
        ({**good, "record": phase("public", tg={})}, "record_tests_equal_online"),
    ):
        row = bml.web_acceptance(broken, ["i"])["instances"]["i"]
        assert not row["ok"] and not row["checks"][check], check
    diff = bml.web_acceptance({**good, "replay": phase("none", te={"t::a": "FAILED", "t::b": "FAILED"})}, ["i"])
    assert diff["instances"]["i"]["differences"] == {"replay.empty": {"t::b": ["PASSED", "FAILED"]}}
    assert bml.web_acceptance({}, ["i"])["failed"] == ["i"]


def test_committed_web_replays_are_sound():
    """The shipped replay archives match their index, pass the structural
    checks, and are exactly the instances the rig acceptance accepted."""
    index = pm.load_web_replay_index(WEB)
    acceptance = json.loads((WEB / "acceptance.json").read_text())
    assert acceptance["kind"] == "d153-web-replay-acceptance"
    assert set(index["instances"]) == set(acceptance["accepted"]) <= WEB_IDS
    for iid, entry in index["instances"].items():
        data = (WEB / entry["file"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"] and len(data) == entry["size"], iid
        doc = pm.check_web_replay(json.loads(data), iid)
        assert doc["tunnels"] == entry["tunnels"] and doc["exchanges"]
        row = acceptance["instances"][iid]
        assert row["ok"] and all(row["checks"].values()), iid
        assert row["rewards"]["online.gold"] == row["rewards"]["replay.gold"] == 1.0
        assert row["rewards"]["online.empty"] == row["rewards"]["replay.empty"] == 0.0
    names = {p.name for p in WEB.iterdir()}
    assert names == {"webreplayd.py", "index.json", "acceptance.json"} | {e["file"] for e in index["instances"].values()}


def test_backend_starts_the_replay_server_for_a_dev_verify(synthetic, tmp_path, monkeypatch):
    """Work's dev backend (mode dev, web_replay_dir) over the real pymirror:
    an offline verify of a recorded instance gets the archive with the
    replay, pymirrord plus webreplayd started under -I -S, and the proxy
    and CA variables in the verify process only; a Judge mode refuses the
    parameter and an instance without a recording is unchanged."""
    pytest.importorskip("nemo_evaluator.sandbox.manager", reason="needs NeMo Evaluator 230c8411")
    tb = _load(ROOT / "setup" / "tests" / "test_backend.py", "d153_wp5_backend_helpers")
    from d153nel import backend, pymirror

    mirror_dir, lock = synthetic
    lock["instances"][tb.SWE_TASK] = lock["instances"]["plain__inst-2"]
    (mirror_dir / "verify-mirror.lock").write_text(json.dumps(lock))
    web = _web_dir(tmp_path, instance=tb.SWE_TASK)
    monkeypatch.setattr(pymirror, "_MIRRORS", {})
    monkeypatch.setenv("D153_MIRROR_WORK", str(tmp_path / "work"))
    import signal as _signal

    saved = {s: _signal.getsignal(s) for s in (_signal.SIGTERM, _signal.SIGINT)}
    try:
        with pytest.raises(ValueError, match="dev verify only"):
            backend.BackendConfig.from_dict(tb.cfg(tmp_path, mode="score", mirror_dir=str(mirror_dir),
                                                   web_replay_dir=str(web)))
        mgr, fake = tb.make_manager(tmp_path, mode="dev", mirror_dir=str(mirror_dir), web_replay_dir=str(web),
                                    mirror=backend.ModuleMirror(pymirror, str(mirror_dir), str(web)))

        async def flow():
            agent = await mgr.acquire(tb.swe_spec("agent"))
            await agent.exec("true # agent")
            await mgr.release(agent)
            verify = await mgr.acquire(tb.swe_spec("verify"))
            await verify.exec("bash /tests/test.sh # verify")
            env = dict(verify._extra_env)
            await mgr.release(verify)
            return env

        env = tb.run(flow())
    finally:
        for s, handler in saved.items():
            _signal.signal(s, handler)
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://127.0.0.1:24691"
    assert env["REQUESTS_CA_BUNDLE"] == env["SSL_CERT_FILE"] == "/opt/d153/mirror/webreplay/tls/ca.pem"
    starts = [c[1][2] for c in fake.calls if c[0] == "exec_start"]
    servers = [a for a in starts if a[:3] == [tb.PY311, "-I", "-S"] and len(a) > 3 and a[3].endswith(".py")]
    assert [a[3] for a in servers] == ["/opt/d153/pymirrord.py", "/opt/d153/mirror/webreplay/webreplayd.py"]
    agent_cmd = next(a for a in starts if a[-1] == "true # agent")
    verify_cmd = next(a for a in starts if a[-1] == "bash /tests/test.sh # verify")
    assert not any(a.startswith(("HTTPS_PROXY=", "SSL_CERT_FILE=")) for a in agent_cmd)
    assert "HTTPS_PROXY=http://127.0.0.1:24691" in verify_cmd
    files = {path for (_, path) in fake.files}
    assert {"/opt/d153/mirror/webreplay/exchanges.json", "/opt/d153/mirror/webreplay/tls/leaf.key"} <= files
    events = [r for r in tb.records(tmp_path, "sandboxes.jsonl") if r.get("event") == "mirror"]
    assert events[-1]["services"] == ["webreplayd"] and events[-1]["network"] == "none"


# == copies and wording ==


def test_byte_copies_under_tests():
    for name in ("pymirror.py", "pymirrord.py"):
        assert (COPIES / name).read_bytes() == (D153NEL / name).read_bytes(), name


# sha256 of lowercase words and word pairs that must not appear (kept as
# digests, as in setup/tests/test_packaging.py, so this file has none of them).
FORBIDDEN = {
    "9877f886f03e5e1c520003c8fbf3ce3e81cf2dd1dc4548c96cc475614cb3f87c",
    "ecc4873a1694eb0de0b33d68f0df091d6816127c1422266399700d02599a8628",
    "be379a30f1aa05d130468f4818fc077ccd2a8b9c972cf5dc901eed1be8587ab8",
    "321c488cf85e06899910dc4fd590888b394b98951d6e00ea65a67ed5dc91c1d6",
    "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
    "d72bd483e685551c59d12b79216d029739a2f351926c813f2a93a1d91ae2b77c",
    "d2ea6e1a815b67e01364221bd6e451bc4794c088efadd5755ce67ccf7dfd6181",
    "6f62b818bc191f7b48a9ea30659c29c6a60053c5ffc5a86b57354d1163ab931a",
    "475f9fd3d326cd0903ef4242f177c2bbe871570885a853101e99d4e4daaa5be6",
    "1d326d129d33330df183e87d42ec7cab9d05deec530d2db640afa1d4072407f2",
    "1865e4f9be9639fc76d7d4da8ee25eaa7421f6837accb67516937e69469ea7e4",
    "e7a9e228e415a4dc70a91882a6d689dbcb9057ce66d3c2bdf3b3fcef941661e9",
    "7b8bd6c0abf53d22888beafc48830e1156907dd4ec7e6ea31e55a0dd6dc5a969",
    "fe672956d62c2de053986d1c1021b0787dde9cd3f16dd98c65aaba6ba705631b",
    "d334cbac4bb3f242dfe5e11a656333345ce05c8409bc347be201f2447e14b480",
    "0a5d17d3b19f82f8340d3977609aa9e86b4ad8b9bd71bd9eced9271f1d5b2e4a",
    "315542a7d26da46c33a37b5023828f04d3b68c352fc292870a480a0274d7bd56",
    "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
    "8ee9938e4b960a50540f1ca9299facc5a5f342d0848b402c322fd14592e4bc32",
    "3d099d0f13df9d0bb4427a6ce99d61b988861761e286d6e34b17d6371b46b13f",
    "eb9e5c2a708dd6c4b57088c96553de8303cf431b5e42a0630625fa08d8dd6d6b",
    "2a82e52f9257715a3a4c1ea76d7bec6e8429301c40f12a69b6b9c257e91b93dd",
    "86572da69791cf41f87fad73ee98d6dde00d247f67ab8a1d1bd6bde96503b99f",
}
OWN = [D153NEL / "pymirror.py", D153NEL / "pymirrord.py", ROOT / "setup" / "build_mirror_lock.py", Path(__file__),
       ROOT / "environment" / "web-replay" / "webreplayd.py"]
# The web replay's own metadata files (the recorded third party bodies in the
# per instance archives are base64 and checked for site values separately).
WEB_META = [ROOT / "environment" / "web-replay" / n for n in ("index.json", "acceptance.json")]
# Built from pieces so that this file does not match itself.
SITE_PATH = re.compile("(" + "|".join(["/" + "gpfs", "/" + "lustre", "/" + "mmfs", "/" + "scratch/", "/" + "Users/",
                                        "/" + "home/", r"\." + r"ssh\b", "id_" + "rsa", "id_" + "ed25519",
                                        r"\bsk" + r"-[A-Za-z0-9]{16,}"]) + ")")
DASH = re.compile(r"[\u2012\u2013\u2014\u2015]|\s-{1,3}\s|\w--\w")


def _digests(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    grams = words + [f"{a} {b}" for a, b in zip(words, words[1:])]
    return {hashlib.sha256(g.encode()).hexdigest() for g in grams}


def _prose(path: Path) -> list[str]:
    """Comments and docstrings of a Python file."""
    text = path.read_text()
    out = [line.split("#", 1)[1] for line in text.splitlines() if "#" in line and line.strip().startswith("#")]
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node)
            if doc:
                out += doc.splitlines()
    return out


@pytest.mark.parametrize("path", OWN + [LOCK] + WEB_META, ids=lambda p: p.name)
def test_wording_and_site_values(path):
    text = path.read_text()
    assert not _digests(text) & FORBIDDEN, path.name
    assert not SITE_PATH.search(text), SITE_PATH.search(text).group(0)
    if path.suffix == ".py":
        for line in _prose(path):
            assert not DASH.search(line), f"{path.name}: {line.strip()[:80]}"
    else:
        assert not re.search(r"[\u2012\u2013\u2014\u2015]", text)


def test_web_replay_archives_carry_no_site_values():
    """The recorded exchanges name public hosts only: no site path, no
    deny listed word in the URLs, the headers or the text bodies (decoded
    from their content encoding; image bytes are not text)."""
    import gzip

    index = pm.load_web_replay_index(WEB)
    for entry in index["instances"].values():
        doc = json.loads((WEB / entry["file"]).read_text())
        text = [e["method"] + " " + e["url"] for e in doc["exchanges"]]
        for exchange in doc["exchanges"]:
            for response in exchange["responses"]:
                headers = {k.lower(): v for k, v in response["headers"]}
                text += [f"{k}: {v}" for k, v in response["headers"]]
                body = base64.b64decode(response["body_b64"])
                if headers.get("content-encoding") == "gzip":
                    body = gzip.decompress(body)
                if headers.get("content-type", "text/").startswith(("text/", "application/json")):
                    text.append(body.decode("latin-1"))
        joined = "\n".join(text)
        assert not SITE_PATH.search(joined), (entry["file"], SITE_PATH.search(joined).group(0))
        assert not _digests(joined) & FORBIDDEN, entry["file"]

