"""The route configuration: one TOML or JSON file kept outside the repository (config.example.toml).

Relative paths resolve against the file's directory. Secrets (the route's
receipt key, the proposer gateway's token, the Daytona or E2B keys of the route's
admission and proposer organizations, the operator token for the gateway) are read from the files named here
and never printed; tokens that reach the route are stored as sha256 only.
The settled values of decision 3 (``gpt-6.1-sol``, Codex 0.162.1, reasoning
effort xhigh, a 7200 s episode) are checked, not chosen here.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import stat
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[2]
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
ROLES = ("gateway", "operator")
MODEL = "gpt-6.1-sol"
CODEX_VERSION = "0.162.1"
EFFORT = "xhigh"
EPISODE_S = 7200
CONVERTER_NAMES = ("harbor-archive", "tmax-zip")
# Converters whose tasks ship no working reference solution: their reference check is reported, not required.
STUB_CONVERTERS = ("tmax-zip",)
# Sandbox providers of the route and the name of their organization unit.
PROVIDERS = {"daytona": "organization", "e2b": "team"}


class ConfigError(Exception):
    pass


def token_sha256(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def read_secret(path, what):
    path = Path(path)
    try:
        info = path.stat()
        value = path.read_text().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the {what} file ({exc.strerror or type(exc).__name__})") from None
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ConfigError(f"the {what} file must not be readable by group or others (mode 600)")
    if not value:
        raise ConfigError(f"the {what} file is empty")
    return value


def _load(path):
    raw = Path(path).read_bytes()
    if str(path).endswith(".toml"):
        import tomllib
        return tomllib.loads(raw.decode("utf-8"))
    return json.loads(raw)


def _int(raw, key, default, *, low=0, allow_none=False):
    value = raw.get(key, default)
    if value is None and allow_none:
        return None
    if type(value) is not int or value < low:
        raise ConfigError(f"{key} is an integer of at least {low}")
    return value


def _num(raw, key, default=None):
    value = raw.get(key, default)
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value < float("inf"):
        raise ConfigError(f"{key} is a non negative number")
    return float(value)


class BudgetConfig:
    def __init__(self, raw, route):
        self.route = route
        self.max_chains = _int(raw, "max_chains", None, low=1, allow_none=True)
        self.max_episodes = _int(raw, "max_episodes", None, low=1, allow_none=True)
        self.tokens = _int(raw, "tokens", None, low=1, allow_none=True)
        self.episode_reserve_tokens = _int(raw, "episode_reserve_tokens", 2_000_000)
        self.review_tokens = _int(raw, "review_tokens", 200_000)
        self.usd = _num(raw, "usd")
        self.episode_reserve_usd = _num(raw, "episode_reserve_usd", 5.0)
        prices = raw.get("prices") or {}
        if prices and (not isinstance(prices, dict) or not {"input_per_mtok", "output_per_mtok"} <= set(prices)):
            raise ConfigError("budget.prices has input_per_mtok and output_per_mtok (USD per million tokens)")
        self.prices = {k: float(v) for k, v in prices.items()}
        if route == "api_key" and (self.usd is None or not self.prices):
            raise ConfigError("the API key route needs budget.usd and budget.prices")


class Config:
    def __init__(self, path, *, read_secrets=True):
        self.path = Path(path).resolve()
        self.base = self.path.parent
        raw = _load(self.path)
        self.raw = raw
        p = self._path
        self.state_dir = p(raw["state_dir"])
        self.signing_key_file = p(raw["signing_key_file"])
        self.data_policy = p(raw.get("data_policy") or TASK_ROOT / "environment" / "data-policy.json")
        self.run_id = str(raw.get("run_id", "d153-envroute"))
        if not NAME.match(self.run_id):
            raise ConfigError("run_id is a short name")
        listen = raw.get("listen") or {}
        self.host = listen.get("host", "127.0.0.1")
        self.port = int(listen.get("port", 28760))
        self.load_tokens(raw)

        prop = raw.get("proposer") or {}
        self.model = prop.get("model", MODEL)
        self.harness = prop.get("harness", "codex")
        self.codex_version = prop.get("codex_version", CODEX_VERSION)
        self.effort = prop.get("reasoning_effort", EFFORT)
        self.episode_s = _int(prop, "episode_timeout_s", EPISODE_S, low=1)
        if (self.model, self.harness, self.codex_version, self.effort, self.episode_s) != (MODEL, "codex", CODEX_VERSION,
                                                                                           EFFORT, EPISODE_S):
            raise ConfigError("the proposer is settled (decision 3): gpt-6.1-sol in Codex 0.162.1 at reasoning effort "
                              "xhigh, 7200 s per episode")
        self.route = prop.get("route", "chatgpt")
        if self.route not in ("chatgpt", "api_key"):
            raise ConfigError("proposer.route is chatgpt (the ChatGPT login through the gateway) or api_key (the backup)")
        self.proposer_token_file = p(prop["gateway_token_file"]) if prop.get("gateway_token_file") else None
        self.base_url_file = p(prop["base_url_file"]) if prop.get("base_url_file") else None
        self.context_window = prop.get("context_window", 500000 if self.route == "chatgpt" else None)
        self.chatgpt_auth_file = p(prop["chatgpt_auth_file"]) if prop.get("chatgpt_auth_file") else None
        self.allowed_plans = tuple(prop.get("allowed_plans", ("pro",)))
        if self.route == "chatgpt" and (self.chatgpt_auth_file is None or not self.allowed_plans):
            raise ConfigError("the ChatGPT route needs proposer.chatgpt_auth_file and proposer.allowed_plans (the plan check)")
        self.blocked_hosts = [str(h) for h in prop.get("blocked_hosts", [])]
        self.blocked_url_patterns = [str(h) for h in prop.get("blocked_url_patterns", [])]
        self.serper_key_file = p(prop["serper_key_file"]) if prop.get("serper_key_file") else None

        aes = raw.get("aes") or {}
        self.aes_root = p(aes["root"]) if aes.get("root") else None
        self.aes_settings = p(aes["settings_file"]) if aes.get("settings_file") else None
        self.aes_tree_sha256 = aes.get("tree_sha256")

        # Two sandbox organizations of the route's own (any key of a Daytona organization or an E2B team can
        # reach every sandbox of it): [daytona] or [e2b] runs admission (the AutoEnvScaling validation and rubric
        # review trials, the offline trials, the sandbox builder); its proposer table runs the proposer sandboxes
        # and the child trials of their tools. The proposer's key, which reaches its sandbox, must not reach
        # admission. sandbox_provider picks the table (daytona, the default, or e2b).
        self.provider = raw.get("sandbox_provider", "daytona")
        if self.provider not in PROVIDERS:
            raise ConfigError(f"sandbox_provider is one of {list(PROVIDERS)}")
        org_key = PROVIDERS[self.provider]
        day = raw.get(self.provider) or {}
        if not isinstance(day, dict):
            raise ConfigError(f"{self.provider} is a table")
        self.key_file = p(day["key_file"]) if day.get("key_file") else None
        self.organization = str(day.get(org_key, ""))
        self.daytona_api_url = day.get("api_url") if self.provider == "daytona" else None
        self.daytona_target = day.get("target") if self.provider == "daytona" else None
        self.work_key_files = [p(x) for x in day.get("work_key_files", [])]
        self.ledger = p(day.get("ledger") or (self.state_dir / "ledger" / f"{self.provider}-ledger.jsonl"))
        prop_day = day.get("proposer") or {}
        if not isinstance(prop_day, dict):
            raise ConfigError(f"{self.provider}.proposer is a table (key_file, {org_key}, ledger)")
        # E2B only, the operator's decision D3 (b) of 2026-11-08 (issue 17): with one E2B key, admission, the
        # proposer, Work and the Judge share one team and are kept apart by the route's tags (d153_run,
        # d153_role, e2b.metadata) only. shared_team = true accepts that, like the waiver of team_isolation
        # (WP-v3-7); the proposer table may then leave out its key file and team, which default to admission's.
        self.shared_team = day.get("shared_team", False)
        if type(self.shared_team) is not bool:
            raise ConfigError(f"{self.provider}.shared_team is true or false")
        if self.shared_team and self.provider != "e2b":
            raise ConfigError("shared_team is an E2B setting (operator decision D3); Daytona keeps two organizations")
        self.proposer_key_file = p(prop_day["key_file"]) if prop_day.get("key_file") else None
        self.proposer_organization = str(prop_day.get(org_key, ""))
        if self.shared_team:
            self.proposer_key_file = self.proposer_key_file or self.key_file
            self.proposer_organization = self.proposer_organization or self.organization
            if self.proposer_organization != self.organization:
                raise ConfigError("with e2b.shared_team the proposer's team is the admission team")
        self.proposer_ledger = p(prop_day.get("ledger")
                                 or (self.state_dir / "ledger" / f"{self.provider}-proposer-ledger.jsonl"))
        if self.proposer_ledger == self.ledger:
            raise ConfigError(f"{self.provider}.proposer.ledger differs from {self.provider}.ledger (one ledger per "
                              f"{org_key})")
        # E2B only: more metadata on every route sandbox (a team shared with other work tells them apart by it).
        extra = day.get("metadata", {}) if self.provider == "e2b" else {}
        if not isinstance(extra, dict) or not all(isinstance(k, str) and isinstance(v, str) and NAME.match(k)
                                                  and NAME.match(v) for k, v in extra.items()):
            raise ConfigError("e2b.metadata is a table of short names")
        self.sandbox_metadata = dict(extra)
        # The earlier, Daytona only names of the same settings.
        self.daytona_key_file, self.daytona_organization = self.key_file, self.organization
        self.proposer_daytona_key_file = self.proposer_key_file
        self.proposer_daytona_organization = self.proposer_organization

        lim = raw.get("limits") or {}
        self.max_live = _int(lim, "max_live", 16, low=1)
        self.max_live_during_round = _int(lim, "max_live_during_round", 12, low=1)
        if self.max_live_during_round > self.max_live:
            raise ConfigError("limits.max_live_during_round is at most limits.max_live")
        self.round_signal_file = p(lim.get("round_signal_file") or (self.state_dir / "ROUND"))
        self.child_reserve = _int(lim, "child_reserve", 2)
        if 1 + self.child_reserve > self.max_live_during_round:
            raise ConfigError("an episode's units (1 + limits.child_reserve) must fit the round cap")
        self.max_concurrent_chains = _int(lim, "max_concurrent_chains", 6, low=1)
        self.max_revisions = _int(lim, "max_revisions", 2)
        self.infra_retries = _int(lim, "infra_retries", 2)
        self.auto_revise = bool(lim.get("auto_revise", True))
        self.poll_s = float(lim.get("poll_s", 5.0))
        # How long units of a crashed process stay counted after a restart when the stop cleanup cannot
        # confirm they ended (the longest sandbox lifetime: a child trial's 3 h, plus a margin).
        self.restart_hold_s = _int(lim, "restart_hold_s", 11400, low=0)

        self.budget = BudgetConfig(raw.get("budget") or {}, self.route)

        adm = raw.get("admission") or {}
        assets = TASK_ROOT / "tests" / "assets"
        self.heldout_tb21 = p(adm.get("heldout_tb21") or assets / "harbor" / "terminal-bench-2-1.tar")
        self.heldout_swe = p(adm.get("heldout_swe") or assets / "harbor" / "swebench-verified@1.0.tar")
        self.protected_table = p(adm["protected_table"]) if adm.get("protected_table") else None
        self.agent_log = p(adm["agent_log"]) if adm.get("agent_log") else None
        self.integrity = p(adm.get("integrity") or TASK_ROOT / "tests" / "integrity.py")
        # Exact files (sha256) the operator read and admits although expand.py cannot read them (screens.py).
        allow = adm.get("unscanned_allow_sha256", [])
        if not isinstance(allow, list) or not all(isinstance(x, str) and HEX64.fullmatch(x) for x in allow):
            raise ConfigError("admission.unscanned_allow_sha256 is a list of sha256 hex digests")
        self.unscanned_allow = tuple(allow)

        img = raw.get("image") or {}
        self.builder = img.get("builder", "command")
        if self.builder not in ("command", "daytona", "e2b"):
            raise ConfigError("image.builder is command, daytona or e2b")
        if self.builder != "command" and self.builder != self.provider:
            raise ConfigError("image.builder runs on the route's sandbox_provider (or is command)")
        self.build_command = list(img.get("command") or [])
        self.build_command_env = list(img.get("command_env") or [])
        self.registry = str(img.get("registry", ""))
        self.namespace = str(img.get("namespace", ""))
        self.gate_config = p(img["gate_config"]) if img.get("gate_config") else None
        self.builder_image = str(img.get("builder_image", ""))
        # The Daytona builder's push runs on the operator host (imaging.CommandPusher): no credential enters
        # the builder sandbox, where the environment's RUN lines run with open internet.
        if "push_auth_file" in img or "builder_auth_path" in img:
            raise ConfigError("image.push_auth_file is gone: the Daytona builder holds no credential; the operator "
                              "host pushes its tarball with image.push_command")
        self.push_command = list(img.get("push_command") or [])
        self.push_command_env = list(img.get("push_command_env") or [])
        if not all(isinstance(a, str) for a in self.push_command + self.push_command_env):
            raise ConfigError("image.push_command and image.push_command_env are lists of strings")
        self.build_timeout_s = _int(img, "timeout_s", 3600, low=1)
        # The image reference the offline trials run: the gate pin Work runs (default) or the registry
        # reference by the same digest.
        self.verify_by = img.get("verify_by", "pin")
        if self.verify_by not in ("pin", "registry"):
            raise ConfigError("image.verify_by is pin or registry")
        if self.builder == "command" and img and not self.build_command:
            raise ConfigError("image.command is required with image.builder command")

        gw = raw.get("gateway") or {}
        self.gateway_url = (gw.get("url") or "").rstrip("/") or None
        self.gateway_token_file = p(gw["operator_token_file"]) if gw.get("operator_token_file") else None
        self.gateway_public_key = gw.get("public_key")
        if self.gateway_public_key is not None and not re.fullmatch(r"[0-9a-f]{64}", self.gateway_public_key):
            raise ConfigError("gateway.public_key is the gateway's Ed25519 public key in hex")
        self.gateway_cafile = p(gw["cafile"]) if gw.get("cafile") else None
        self.sources = []
        for entry in (raw.get("build") or {}).get("sources") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("repo"), str) or not isinstance(entry.get("path"), str):
                raise ConfigError("each build source names repo and path (a glob)")
            if entry.get("converter") not in CONVERTER_NAMES:
                raise ConfigError(f"build source converters are {list(CONVERTER_NAMES)}")
            revisions = entry.get("revisions", [entry["revision"]] if "revision" in entry else [])
            if not isinstance(revisions, list) or not revisions or not all(
                    isinstance(r, str) and COMMIT.fullmatch(r) for r in revisions):
                raise ConfigError("each build source pins its revision (revision, or revisions: a list of 40 hex "
                                  "commits of the dataset); a receipt at any other revision is refused")
            required = entry.get("reference_required", entry["converter"] not in STUB_CONVERTERS)
            self.sources.append({"repo": entry["repo"], "path": entry["path"], "converter": entry["converter"],
                                 "revisions": sorted(set(revisions)), "reference_required": bool(required)})
        self.read_secrets = read_secrets

    def _path(self, value):
        path = Path(value)
        return path if path.is_absolute() else (self.base / path)

    def load_tokens(self, raw):
        self.tokens = []
        seen = set()
        for entry in raw.get("tokens") or []:
            name, digest, role = entry.get("name"), str(entry.get("sha256", "")).lower(), entry.get("role")
            if not isinstance(name, str) or not NAME.match(name) or not HEX64.match(digest) or role not in ROLES:
                raise ConfigError("each token needs a name, the sha256 hex of the token and a role (gateway or operator)")
            if digest in seen:
                raise ConfigError("a token digest is listed twice")
            seen.add(digest)
            self.tokens.append((name, digest, role))

    def authenticate(self, token):
        if not token:
            return None
        digest = token_sha256(token)
        found = None
        for name, expected, role in self.tokens:
            if hmac.compare_digest(digest, expected):
                found = (name, role)
        return found

    def secret(self, path, what):
        if path is None:
            raise ConfigError(f"the configuration names no {what} file")
        return read_secret(path, what)
