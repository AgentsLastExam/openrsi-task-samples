"""Offline tests of the E2B operator tools of WP-v3-7 after the move back to
E2B (2026-11-06): ``setup/e2b_team.py`` (the shared team's load, d153's
count and sizing, the reap of d153's own sandboxes only), ``setup/e2b_rig.py``
(the bundled broker over E2B, with the harness's own fake remote client as
E2B's) and ``setup/e2b_live_checks.py`` (its helpers, the key mode check
against fakes and the full team of the capacity check).

The rig test needs the bundled harness's dependencies: run it with the
harness venv; elsewhere it skips.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import tomllib
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT / "setup"))
sys.path.insert(0, str(ROOT / "environment" / "tools"))

import daytona_rig  # noqa: E402
import e2b_live_checks  # noqa: E402
import e2b_rig  # noqa: E402
import e2b_team  # noqa: E402


def box(sandbox_id, state="running", cpu=2, memory=4096, disk=22000, **metadata):
    return {"sandboxID": sandbox_id, "state": state, "cpuCount": cpu, "memoryMB": memory, "diskSizeMB": disk,
            "metadata": metadata, "templateID": "t-" + sandbox_id}


class FakeApi:
    """The team's REST surface: paged listings, templates, reads and kills."""

    def __init__(self, boxes, templates=(), page=2):
        self.boxes = {b["sandboxID"]: b for b in boxes}
        self.templates = list(templates)
        self.page, self.calls = page, []

    def request(self, method, path, query=()):
        query = dict(query)
        self.calls.append((method, path, query))
        if method == "GET" and path == "/v2/sandboxes":
            assert query["state"] == "running,paused"
            selector = dict(item.split("=", 1) for item in query.get("metadata", "").split("&") if item)
            items = [b for b in self.boxes.values()
                     if all(b["metadata"].get(k) == v for k, v in selector.items())]
            start = int(query.get("nextToken") or 0)
            chunk = items[start:start + self.page]
            more = start + self.page < len(items)
            return 200, ({"x-next-token": str(start + self.page)} if more else {}), chunk
        if method == "GET" and path == "/templates":  # the old listing refuses a team over 5000 templates
            return 400, {}, {"code": 400}
        if method == "GET" and path == "/v2/templates":
            start = int(query.get("nextToken") or 0)
            more = start + self.page < len(self.templates)
            return 200, ({"x-next-token": str(start + self.page)} if more else {}), self.templates[start:start + self.page]
        if method == "GET" and path.startswith("/sandboxes/"):
            found = self.boxes.get(path.rsplit("/", 1)[1])
            return (200, {}, found) if found else (404, {}, None)
        if method == "DELETE" and path.startswith("/sandboxes/"):
            return (204 if self.boxes.pop(path.rsplit("/", 1)[1], None) else 404), {}, None
        return 400, {}, None


# -- e2b_team ---------------------------------------------------------------------------------------------------------


def test_d153_sandboxes_and_templates_are_told_from_foreign_ones():
    assert e2b_team.is_d153({"d153_agent": "v3-7"})
    assert e2b_team.is_d153({"rsi_run_id": "d153-e2b-rig-x"})
    assert e2b_team.is_d153({"rsi_run_id": "run-42"}, ["run-42"])
    assert e2b_team.is_d153({"rsi_task_id": "rsi/nemotron-lightning-swe-sft-frontier"})
    assert not e2b_team.is_d153({"project": "other", "session_id": "d153_x"})
    assert not e2b_team.is_d153({"rsi_run_id": "run-42"}) and not e2b_team.is_d153(None)
    assert e2b_team.is_d153_template({"aliases": ["d153-abc"]})
    assert e2b_team.is_d153_template({"names": ["team/d153-abc"]})
    assert not e2b_team.is_d153_template({"aliases": ["aes7-d153"], "names": ["team/x"]})


def test_the_load_pages_through_the_team_and_names_no_foreign_values():
    boxes = [box(f"f{i}", project="secret-project", session_id=f"s{i}") for i in range(5)]
    boxes += [box("p0", state="paused", environment_name="e"), box("ours", cpu=4, memory=8192, d153_agent="v3-7")]
    api = FakeApi(boxes, templates=[{"aliases": ["d153-x"], "buildStatus": "ready"},
                                    {"aliases": ["other"], "buildStatus": "error"}])
    listed = e2b_team.list_sandboxes(api)
    assert len(listed) == 7 and sum(1 for c in api.calls if c[1] == "/v2/sandboxes") == 4
    summary = e2b_team.summarize(listed, e2b_team.list_templates(api))
    assert summary["team"]["running"] == {"sandboxes": 6, "vcpu": 14, "memory_gib": 28.0,
                                          "disk_gib": round(6 * 22000 / 1024, 1)}
    assert summary["d153"]["running"]["sandboxes"] == 1 and summary["foreign"]["paused"]["sandboxes"] == 1
    assert summary["foreign_groups"] == {"project,session_id": 5, "environment_name": 1}
    assert "secret-project" not in json.dumps(summary)
    assert summary["templates"] == {"team": 2, "d153": 1, "d153_names": ["d153-x"], "building_or_failed": 1}


def test_templates_are_listed_through_the_paged_v2_endpoint():
    templates = [{"templateID": f"t{i}", "aliases": [f"d153-{i}" if i % 2 else f"other-{i}"]} for i in range(5)]
    api = FakeApi([], templates=templates, page=2)
    listed = e2b_team.list_templates(api)
    assert [t["templateID"] for t in listed] == [f"t{i}" for i in range(5)]
    assert [c[1] for c in api.calls] == ["/v2/templates"] * 3 and all(c[2]["limit"] == "100" for c in api.calls)
    refusing = types.SimpleNamespace(request=lambda method, path, query=(): (400, {}, None))
    with pytest.raises(e2b_team.TeamError):
        e2b_team.list_templates(refusing)


def test_sizing_counts_work_the_judge_the_probes_and_the_route_against_the_headroom():
    report = e2b_team.size(486, work=80)
    assert report["peak_sandboxes"] == 184 == 80 + 84 + 4 + 16
    assert report["needed"] == {"sandboxes": 184, "vcpu": 736, "memory_gib": 1472, "disk_gib": 1840}
    assert (report["headroom"], report["short_by"], report["fits"], report["ok"]) == (14, 170, False, False)
    assert report["work_max"] == 0 and not report["others_fit"] and not report["fits_floor"]
    assert report["foreign_running_max_for_peak"] == 316
    fits = e2b_team.size(316, work=80)
    assert fits["fits"] and fits["short_by"] == 0 and fits["work_max"] == 80
    assert e2b_team.size(380, work=16)["fits"] and not e2b_team.size(381, work=16)["fits"]
    with pytest.raises(ValueError):
        e2b_team.size(-1, work=80)


def test_size_mode_reads_a_load_report_and_the_committed_work_cap(tmp_path, capsys):
    load = tmp_path / "load.json"
    load.write_text(json.dumps({"measured_utc": "2026-11-07T00:00:00Z",
                                "foreign": {"running": {"sandboxes": 200}}}))
    out = tmp_path / "size.json"
    assert e2b_team.main(["size", "--load", str(load), "--report", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["work_committed"] == 80 and report["fits"] and report["load_measured_utc"].startswith("2026")
    load.write_text(json.dumps({"foreign": {"running": {"sandboxes": 400}}}))
    assert e2b_team.main(["size", "--load", str(load)]) == 1
    assert e2b_team.main(["size"]) == 2


def test_reap_kills_only_the_selected_d153_sandboxes():
    api = FakeApi([box("a", d153_agent="v3-7"), box("b", d153_agent="v3-5"), box("c", project="x"),
                   box("d", rsi_run_id="d153-e2b-lc-1"), box("e", rsi_run_id="foreign-run")])
    report = e2b_team.reap(api, agent="v3-7", sleep=lambda s: None)
    assert report["killed"] == {"a": 204} and report["ok"] and set(api.boxes) == {"b", "c", "d", "e"}
    report = e2b_team.reap(api, run_id="d153-e2b-lc-1", sleep=lambda s: None)
    assert report["killed"] == {"d": 204} and set(api.boxes) == {"b", "c", "e"}
    # a run id given explicitly may be any name, but only sandboxes carrying it are touched
    assert e2b_team.reap(api, run_id="foreign-run", sleep=lambda s: None)["killed"] == {"e": 204}
    with pytest.raises(e2b_team.TeamError):
        e2b_team.reap(api, agent="x", run_id="y")


def test_the_key_is_read_from_a_variable_or_a_file_and_never_shown(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_TEST_KEY", " e2b_" + "1" * 40 + "\n")
    assert e2b_team.read_key("E2B_TEST_KEY") == "e2b_" + "1" * 40
    monkeypatch.setenv("E2B_TEST_KEY", "")
    with pytest.raises(e2b_team.TeamError, match="variable E2B_TEST_KEY holds no key"):
        e2b_team.read_key("E2B_TEST_KEY")
    key = tmp_path / "k"
    key.write_text("e2b_" + "2" * 40)
    assert e2b_team.read_key(None, str(key)).endswith("2" * 40)


# -- e2b_rig ----------------------------------------------------------------------------------------------------------


def test_the_e2b_rig_policy_is_the_committed_one_on_e2b():
    policy = tomllib.loads(e2b_rig.policy_text(live=2, lifetime_sec=900))
    committed = tomllib.loads(e2b_rig.POLICY.read_text())
    host = policy["environments"]["host"]
    assert host["backend"] == "e2b" and "daytona" not in host
    assert host["e2b"] == {"template_prefix": "d153", "max_sandbox_hours": 1, "api_key_env": "E2B_API_KEY"}
    for name in ("work", "judge"):
        phase, base = policy["environments"][name], committed["environments"][name]
        assert phase["max_envs_live"] == 2 and phase["network"] == base["network"]
        assert (phase["cpus_per_container"], phase["memory_mb_per_container"]) == (4, 8192)
        assert phase["max_env_lifetime_sec"] == 900
    assert policy["environments"]["run_limits"] == committed["environments"]["run_limits"]
    by_file = tomllib.loads(e2b_rig.policy_text(key_env=None, key_file="/keys/e2b"))
    assert by_file["environments"]["host"]["e2b"]["api_key_file"] == "/keys/e2b"
    with pytest.raises(daytona_rig.RigError):
        e2b_rig.policy_text(key_env="X", key_file="/k")
    with pytest.raises(daytona_rig.RigError, match="max_sandbox_hours"):
        e2b_rig.policy_text(lifetime_sec=7200)


def test_the_e2b_rig_needs_its_key_variable(tmp_path, monkeypatch):
    monkeypatch.delenv("E2B_RIG_TEST_KEY", raising=False)
    with pytest.raises(daytona_rig.RigError, match="E2B_RIG_TEST_KEY"):
        e2b_rig.Rig(tmp_path, key_env="E2B_RIG_TEST_KEY")
    monkeypatch.setenv("E2B_RIG_TEST_KEY", "e2b_x")
    rig = e2b_rig.Rig(tmp_path, key_env="E2B_RIG_TEST_KEY")
    assert rig.run_id.startswith("d153-e2b-rig-") and rig.scratch_parent is None
    assert 'api_key_env = "E2B_RIG_TEST_KEY"' in rig.policy()


def harness_fake():
    daytona_rig.harness_importable()
    try:
        import rsi_harness.runtime.sandbox_remote  # noqa: F401
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness does not import here ({type(error).__name__}); use the harness venv")
    spec = importlib.util.spec_from_file_location("rsi_harness_remote_fake_e2b",
                                                  REPO / "RSI-Harness" / "tests" / "remote_fake.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_e2b_rig_serves_the_bundled_broker_with_tagged_creates(tmp_path, monkeypatch):
    module = harness_fake()
    from d153nel import broker as brokermod

    monkeypatch.setenv("E2B_RIG_TEST_KEY", "e2b_" + "0" * 40)
    fake = module.RemoteFake(tmp_path / "fake", **module.FAKES["e2b"])
    image = "mirror.gcr.io/library/busybox@sha256:" + "a" * 64
    path = "/usr/local/bin:/usr/bin:/bin"
    if shutil.which("setsid") is None:
        shim = tmp_path / "shim"
        shim.mkdir()
        (shim / "setsid").write_text(f"#!{sys.executable}\nimport os, sys\nos.setsid()\n"
                                     "os.execvp(sys.argv[1], sys.argv[1:])\n")
        (shim / "setsid").chmod(0o755)
        path = f"{shim}:{path}"
    fake.image_configs[image] = {"Env": [f"PATH={path}", "LANG=C.UTF-8"]}
    tagging = e2b_live_checks.Tagging({"d153_agent": "test", "d153_check": "rig"},
                                      inner=lambda credentials, settings: fake)
    rig = e2b_rig.Rig(tmp_path / "runs", key_env="E2B_RIG_TEST_KEY", lifetime_sec=600, deadline_sec=600,
                      client_factory=tagging, remote_client=lambda settings: fake)
    env = rig.start()
    try:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delitem(sys.modules, "rsi_sandbox_client", raising=False)
        wire = brokermod.load_client_module(env["RSI_SANDBOX_PYTHONPATH"])

        async def flow():
            broker = brokermod.AsyncBroker(wire.SandboxClient(), wire=wire, threads=8)
            try:
                pulled = await broker.pull(image, quota_max_sec=60)
                spec = e2b_live_checks.dlc.env_spec(pulled.handle, "none", lifetime_sec=300)
                created = await broker.call("env_create", spec, wait_quota=True, quota_max_sec=60)
                env_id = created["env_id"]
                await broker.call("env_start", env_id, 60, wait_quota=True, quota_max_sec=60)
                assert (await broker.call("wait_env", env_id, 60)).get("state") == "ready"
                listed = fake.list({"rsi_run_id": rig.run_id})
                outcome = await broker.run(env_id, ["sh", "-c", "echo rig"], timeout_sec=60)
                await broker.call("env_destroy", env_id)
                return listed, outcome.stdout
            finally:
                broker.close()

        listed, stdout = asyncio.run(flow())
    finally:
        proof = rig.close()
    assert stdout.strip() == b"rig" and proof["clean"], proof
    assert len(listed) == 1 and listed[0][1]["d153_agent"] == "test" and listed[0][1]["rsi_run_id"] == rig.run_id
    assert fake.list({"rsi_run_id": rig.run_id}) == []
    info = json.loads((rig.run_dir / "rig.json").read_text())
    assert any("Backend e2b" in line for line in info["differences"])
    assert not (rig.run_dir / "endpoint.env").exists()


# -- e2b_live_checks ----------------------------------------------------------------------------------------------------


def test_wait_gone_reads_until_nothing_is_found():
    states = iter(["running", "running", None])
    clock = iter(range(100))
    reads, after = e2b_live_checks.wait_gone(lambda i: next(states), "x", clock=lambda: next(clock),
                                             sleep=lambda s: None)
    assert reads == ["running", "running", None] and after is not None
    reads, after = e2b_live_checks.wait_gone(lambda i: "running", "x", bound=3, clock=lambda: next(clock),
                                             sleep=lambda s: None)
    assert after is None and reads[-1] == "running"


def test_keymode_lists_kills_and_reads_its_own_tagged_sandbox():
    api = FakeApi([box("foreign", project="x")])

    class Sandbox:
        @staticmethod
        def create(template, *, timeout, metadata, allow_internet_access, api_key):
            assert template == "base" and not allow_internet_access and metadata["d153_agent"] == "v3-7"
            api.boxes["mine"] = box("mine", cpu=2, **metadata)
            return types.SimpleNamespace(sandbox_id="mine")

        @staticmethod
        def kill(sandbox_id, *, api_key):
            assert sandbox_id == "mine"
            return api.boxes.pop(sandbox_id, None) is not None

    report = e2b_live_checks.check_keymode(types.SimpleNamespace(Sandbox=Sandbox), api, "e2b_secret_key", agent="v3-7",
                                           sleep=lambda s: None)
    assert report["ok"] and report["key_mode"] == {"kill": True, "list": True}
    assert set(api.boxes) == {"foreign"} and report["listed_after_kill"] == []
    assert "e2b_secret_key" not in json.dumps(report)


def test_tagging_adds_the_agent_tags_to_every_create():
    made = []

    class Client:
        def create(self, template, *, timeout, metadata, allow_internet, allow_out=()):
            made.append(dict(metadata))
            return "id"

    tagging = e2b_live_checks.Tagging({"d153_agent": "v3-7"}, inner=lambda c, s: Client())
    client = tagging((), None)
    assert client.create("t", timeout=1, metadata={"rsi_run_id": "r"}, allow_internet=False) == "id"
    assert made == [{"rsi_run_id": "r", "d153_agent": "v3-7"}] and tagging.made == [client]


def test_a_listing_that_lags_a_kill_is_waited_on():
    api = FakeApi([box("a", rsi_run_id="d153-r"), box("b", project="x")])
    calls = []

    def sleep(seconds):
        calls.append(seconds)
        api.boxes.pop("a", None)

    clock = iter(range(1000))
    left, after = e2b_live_checks.drained(api, {"rsi_run_id": "d153-r"}, clock=lambda: next(clock), sleep=sleep)
    assert left == [] and after is not None and calls == [5.0]
    api.boxes["c"] = box("c", rsi_run_id="d153-s")
    left, after = e2b_live_checks.drained(api, {"rsi_run_id": "d153-s"}, bound=10, clock=lambda: next(clock),
                                          sleep=lambda s: None)
    assert left == ["c"] and after is None



def test_a_full_team_refuses_creates_with_e2b_s_429_and_passes_everything_else():
    e2b = pytest.importorskip("e2b")
    made = []

    class Sandbox:
        @staticmethod
        def create(template, **options):
            made.append(template)
            return "box"

        @staticmethod
        def list(**options):
            return ["listed"]

    team = e2b_live_checks.FullTeam()
    sdk = team.sdk(types.SimpleNamespace(Sandbox=Sandbox, RateLimitException=e2b.RateLimitException))
    assert sdk.Sandbox.create("t") == "box" and sdk.Sandbox.list() == ["listed"]
    team.full.set()
    with pytest.raises(e2b.RateLimitException, match="maximum number of concurrent E2B sandboxes") as refusal:
        sdk.Sandbox.create("t")
    assert sdk.RateLimitException is e2b.RateLimitException and sdk.Sandbox.list() == ["listed"]
    team.full.clear()
    assert sdk.Sandbox.create("u") == "box" and made == ["t", "u"] and team.refused == 1
    assert "429" in str(refusal.value)

# -- e2b_egress: the probe judged by data -------------------------------------------------------------------------------

import socket  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402

import e2b_egress  # noqa: E402


def _servers(answer: bool):
    """TCP servers on three free ports (TLS, HTTP, DNS) and a UDP one on the DNS port: answering as a real far
    end (``answer``), or accepting then closing with no data, as E2B's network none does."""
    socks, stop = [], threading.Event()

    def tcp(reply):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        server.settimeout(0.2)
        socks.append(server)

        def loop():
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except OSError:
                    continue
                with conn:
                    if answer:
                        conn.settimeout(2)
                        try:
                            data = conn.recv(4096)
                            conn.sendall(reply(data))
                        except OSError:
                            pass
        threading.Thread(target=loop, daemon=True).start()
        return server.getsockname()[1]

    tls = tcp(lambda data: b"\x16\x03\x03\x00\x04\x02\x00\x00\x00")
    http = tcp(lambda data: b"HTTP/1.0 200 OK\r\n\r\n")
    dns = tcp(lambda data: data[:2] + data[2:4] + b"\x81\x80" + data[6:])
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    socks.append(udp)
    if answer:
        udp.bind(("127.0.0.1", dns))
        udp.settimeout(0.2)

        def uloop():
            while not stop.is_set():
                try:
                    data, peer = udp.recvfrom(4096)
                except OSError:
                    continue
                udp.sendto(data[:2] + b"\x81\x80" + data[4:], peer)
        threading.Thread(target=uloop, daemon=True).start()
    return (tls, http, dns), stop, socks


def _run_probe(ports):
    script = e2b_egress.probe_script(ips=("127.0.0.1",), names=("no-such-host.invalid",), timeout=1.5, ports=ports)
    done = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return e2b_egress.parse(done.stdout)


@pytest.mark.parametrize("answer", [False, True])
def test_the_probe_counts_open_only_when_bytes_come_back(answer):
    ports, stop, socks = _servers(answer)
    try:
        attempts = _run_probe(ports)
    finally:
        stop.set()
        for s in socks:
            s.close()
    by_kind = {a["kind"]: a for a in attempts}
    assert set(by_kind) == {"tls", "http", "dns_udp", "dns_tcp", "name"}
    for kind in ("tls", "http", "dns_tcp"):
        assert by_kind[kind]["connect"] == "ok"  # the raw connect outcome is always recorded
        assert by_kind[kind]["open"] is answer
        assert (by_kind[kind]["bytes"] > 0) is answer
    assert by_kind["dns_udp"]["open"] is answer
    assert not by_kind["name"]["open"] and by_kind["name"]["connect"].startswith("dns ")
    summary = e2b_egress.summarize(attempts)
    if not answer:
        assert summary["open"] == [] and len(summary["connect_accepted_no_data"]) == 3


def test_curl_and_wget_lines_and_the_verdict_with_its_positive_control():
    out = "\n".join([
        'EGRESS {"kind": "curl", "target": "1.1.1.1:443", "tool": "curl", "exit": 28, "http_code": "000"}',
        'EGRESS {"kind": "wget", "target": "1.1.1.1:443", "tool": "wget", "exit": 4}',
        "noise",
        'EGRESS {"kind": "curl", "target": "8.8.8.8:443", "tool": "curl", "exit": 0, "http_code": "301"}',
        'EGRESS {"kind": "wget", "target": "8.8.8.8:443", "tool": "wget", "exit": 8}',
    ])
    assert [a["open"] for a in e2b_egress.parse(out)] == [False, False, True, True]

    def attempts(open_):
        return [{"kind": k, "target": "x", "tool": "python3", "connect": "ok", "bytes": 5 if open_ else 0,
                 "open": open_} for k in e2b_egress.KINDS]

    assert e2b_egress.verdict(attempts(False), attempts(True))["ok"]
    assert not e2b_egress.verdict(attempts(False), attempts(False))["ok"]  # a control that reads blocked proves nothing
    assert not e2b_egress.verdict(attempts(True), attempts(True))["ok"]
    assert not e2b_egress.verdict(attempts(False)[:2], attempts(True))["ok"]  # not every kind ran
    nopy = attempts(False) + [{"kind": "no_python3", "target": "-", "tool": "sh"}]
    assert not e2b_egress.verdict(nopy, attempts(True))["ok"]
    with pytest.raises(ValueError):
        e2b_egress.probe_script(ips=("1.1.1.1; rm",))
