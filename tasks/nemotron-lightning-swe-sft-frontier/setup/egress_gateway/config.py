"""Gateway configuration: one TOML or JSON file kept outside the repository.

Relative paths in the file resolve against the file's directory. Secrets
(provider keys, the Hugging Face token, the signing key) are read from the
files the configuration names; tokens are stored as sha256 hex only. See
config.example.toml for every key.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import re
import time
import urllib.parse
from pathlib import Path

from . import capacity, chatgpt

ROLES = {
    "work": frozenset({"agent", "hf", "teacher", "receipts", "pypi", "arxiv", "envroute"}),
    "operator": frozenset({"hf", "receipts", "pypi-asof", "connect"}),
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
AGENT_PATHS = {
    "openai": [r"^(?:v1/)?responses$", r"^(?:v1/)?responses/compact$", r"^(?:v1/)?responses/input_tokens$",
               r"^(?:v1/)?responses/[A-Za-z0-9_-]+(?:/input_items|/cancel)?$", r"^(?:v1/)?chat/completions$",
               r"^(?:v1/)?models(?:/[A-Za-z0-9._:-]+)?$"],
    "anthropic": [r"^(?:v1/)?messages$", r"^(?:v1/)?messages/count_tokens$", r"^(?:v1/)?models(?:/[A-Za-z0-9._:-]+)?$"],
}


# Header names (and name prefixes ending in "-") that a tunnel, CDN or front
# adds about the client; dropped from agent route requests.
DEFAULT_STRIP_HEADERS = ("x-forwarded-", "forwarded", "x-real-ip", "true-client-ip", "via", "cf-", "cdn-loop")
# The anthropic-beta value that an OAuth access token (a subscription token)
# needs on the Messages API; merged with the client's own beta values.
DEFAULT_OAUTH_BETA = "oauth-2025-04-20"
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def _tls_or_loopback(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1"))


class ConfigError(Exception):
    pass


def _load(path):
    raw = Path(path).read_bytes()
    if str(path).endswith(".toml"):
        import tomllib
        return tomllib.loads(raw.decode("utf-8"))
    return json.loads(raw)


def token_sha256(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _secret(path, what):
    """The stripped content of a secret file; errors never name the file (its path is a site value)."""
    try:
        value = Path(path).read_text().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the {what} file: {exc.strerror or type(exc).__name__}") from None
    if not value:
        raise ConfigError(f"the {what} file is empty")
    return value


class TeacherConfig:
    def __init__(self, name, raw, base, *, read_secrets=True):
        if not NAME.match(name):
            raise ConfigError("bad teacher name " + repr(name))
        self.name = name
        self.upstream_base_url = str(raw["upstream_base_url"]).rstrip("/")
        if not re.match(r"^https?://[^/<>\s]+", self.upstream_base_url):
            raise ConfigError(f"teacher {name}: upstream_base_url is an http or https URL")
        self.key = _secret(base / raw["key_file"], f"teacher {name} key") if read_secrets else ""
        models = raw.get("models")
        if not isinstance(models, dict) or not models:
            raise ConfigError(f"teacher {name}: models maps policy model names to upstream model ids")
        self.models = {str(k): str(v) for k, v in models.items()}
        # The route's local budgets (a hard stop): budget_tokens is required for
        # the route to serve (the smaller of it and the policy's applies);
        # budget_usd, with prices per policy model name, caps the spend in USD.
        self.budget_tokens, self.budget_usd, self.prices = self.budgets(raw)
        self.max_tokens_per_call = int(raw.get("max_tokens_per_call", 32768))
        self.max_concurrency = int(raw.get("max_concurrency", 4))
        if self.max_tokens_per_call <= 0 or self.max_concurrency <= 0:
            raise ConfigError(f"teacher {name}: max_tokens_per_call and max_concurrency are positive")
        self.timeout_sec = float(raw.get("timeout_sec", 1800))
        self.provider_pin = raw.get("provider_pin")
        self.provider_extra = dict(raw.get("provider_extra") or {})
        # Provider names an aggregator may report in its response for the
        # pinned provider (compared after dropping case and punctuation, so a
        # pin "some-provider" also accepts "Some Provider"); default: the pin.
        names = raw.get("response_providers")
        if names is not None and (not isinstance(names, list) or not all(isinstance(n, str) and n for n in names)):
            raise ConfigError(f"teacher {name}: response_providers is a list of provider names")
        self.response_providers = list(names) if names is not None else ([str(self.provider_pin)] if self.provider_pin else [])
        # With a pin, a response that names no provider cannot show the pin
        # held, so it is refused unless require_provider is false.
        self.require_provider = bool(raw.get("require_provider", bool(self.provider_pin)))
        self.extra_body = dict(raw.get("extra_body") or {})
        self.extra_headers = {str(k): str(v) for k, v in (raw.get("extra_headers") or {}).items()}
        fixed = {"model", "provider", "stream", "messages", "tools", "max_tokens", "max_completion_tokens", "n"}
        if fixed & set(self.extra_body):
            raise ConfigError(f"teacher {name}: extra_body may not set " + ", ".join(sorted(fixed)))

    def budgets(self, raw):
        """(budget_tokens, budget_usd, prices) of one teacher entry, validated."""
        name = self.name
        tokens = raw.get("budget_tokens")
        if tokens is not None and (type(tokens) is not int or tokens <= 0):
            raise ConfigError(f"teacher {name}: budget_tokens must be a positive integer")
        usd = raw.get("budget_usd")
        if usd is not None and (type(usd) not in (int, float) or not usd > 0 or usd != usd or usd == float("inf")):
            raise ConfigError(f"teacher {name}: budget_usd must be a positive number")
        prices = {}
        for model, price in (raw.get("prices") or {}).items():
            if not isinstance(price, dict) or set(price) - {"input_per_mtok", "output_per_mtok"} or not all(
                    type(price.get(k)) in (int, float) and 0 <= price[k] < float("inf")
                    for k in ("input_per_mtok", "output_per_mtok")):
                raise ConfigError(f"teacher {name}: prices maps a policy model name to input_per_mtok and output_per_mtok (USD)")
            prices[str(model)] = {k: float(price[k]) for k in ("input_per_mtok", "output_per_mtok")}
        if usd is not None and any(m not in prices for m in self.models):
            raise ConfigError(f"teacher {name}: budget_usd needs prices for every model of the teacher")
        return tokens, (float(usd) if usd is not None else None), prices


class Config:
    def __init__(self, path, *, read_secrets=True):
        self.path = Path(path).resolve()
        self.base = self.path.parent
        raw = _load(self.path)
        self.raw = raw
        p = self._path
        self.state_dir = p(raw["state_dir"])
        self.signing_key_file = p(raw["signing_key_file"])
        self.data_policy = p(raw["data_policy"]) if raw.get("data_policy") else None
        self.judge_policy = p(raw["judge_policy"]) if raw.get("judge_policy") else None
        self.build_assets = p(raw["build_assets"]) if raw.get("build_assets") else None
        self.public_base_url = (raw.get("public_base_url") or "").rstrip("/") or None
        self.upstream_proxy = raw.get("upstream_proxy") or None
        self.cafile = p(raw["cafile"]) if raw.get("cafile") else None
        listen = raw.get("listen") or {}
        self.host = listen.get("host", "127.0.0.1")
        self.port = int(listen.get("port", 8443))
        self.tls_cert = p(listen["tls_cert"]) if listen.get("tls_cert") else None
        self.tls_key = p(listen["tls_key"]) if listen.get("tls_key") else None
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ConfigError("listen.tls_cert and listen.tls_key go together")
        self.load_tokens(raw)

        agent = raw.get("agent") or {}
        self.agent_enabled = bool(agent.get("enabled", False))
        self.agent_provider = agent.get("provider", "openai")
        if self.agent_provider not in AGENT_PATHS:
            raise ConfigError("agent.provider is openai or anthropic")
        self.agent_upstream = str(agent.get("upstream_base_url", "")).rstrip("/")
        if self.agent_enabled and not self.agent_upstream:
            raise ConfigError("agent.upstream_base_url is required when the agent route is enabled")
        # bearer and x-api-key send a provider API key; oauth (anthropic only)
        # sends a Claude OAuth access token as Authorization: Bearer together
        # with the oauth anthropic-beta value; chatgpt (openai only) sends the
        # access token of a ChatGPT login the gateway owns and refreshes
        # (auth_file, chatgpt.py) with chatgpt-account-id.
        self.agent_auth = agent.get("auth", "bearer" if self.agent_provider == "openai" else "x-api-key")
        if self.agent_auth not in ("bearer", "x-api-key", "oauth", "chatgpt"):
            raise ConfigError("agent.auth is bearer, x-api-key, oauth or chatgpt")
        if self.agent_auth == "oauth" and self.agent_provider != "anthropic":
            raise ConfigError("agent.auth oauth needs agent.provider anthropic")
        if self.agent_auth == "chatgpt" and self.agent_provider != "openai":
            raise ConfigError("agent.auth chatgpt needs agent.provider openai")
        self.agent_key = (_secret(p(agent["key_file"]), "agent provider key")
                          if self.agent_enabled and read_secrets and self.agent_auth != "chatgpt" else "")
        self.agent_oauth_beta = str(agent.get("oauth_beta", DEFAULT_OAUTH_BETA)).strip()
        if self.agent_auth == "oauth" and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", self.agent_oauth_beta):
            raise ConfigError("agent.oauth_beta is one anthropic-beta token")
        self.agent_tools_mode = agent.get("provider_tools", "strip")
        if self.agent_tools_mode not in ("strip", "refuse"):
            raise ConfigError("agent.provider_tools is strip or refuse")
        default_paths = chatgpt.CHATGPT_PATHS if self.agent_auth == "chatgpt" else AGENT_PATHS[self.agent_provider]
        self.agent_paths = [re.compile(x) for x in agent.get("allowed_paths", default_paths)]
        # Models a generation request may name (empty: any); required with auth chatgpt.
        models = agent.get("allowed_models", [])
        if not isinstance(models, list) or not all(isinstance(m, str) and MODEL_NAME.match(m) for m in models):
            raise ConfigError("agent.allowed_models is a list of model names")
        self.agent_allowed_models = list(models)
        # Reasoning efforts a request may name (empty: any; a request naming none passes) and, with auth
        # chatgpt, the service tiers it may name (empty: none may be named).
        for key, attr in (("allowed_reasoning_efforts", "agent_allowed_efforts"),
                          ("allowed_service_tiers", "agent_allowed_service_tiers")):
            values = agent.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) and re.fullmatch(r"[a-z0-9_-]{1,32}", v)
                                                       for v in values):
                raise ConfigError(f"agent.{key} is a list of names")
            setattr(self, attr, list(values))
        self.agent_max_body = int(float(agent.get("max_body_mb", 64)) * 1024 * 1024)
        self.agent_timeout = float(agent.get("timeout_sec", 3600))
        self.agent_websocket = bool(agent.get("websocket", True))
        self.agent_extra_headers = {str(k): str(v) for k, v in (agent.get("extra_headers") or {}).items()}
        self.agent_extra_denied_fields = list(agent.get("extra_denied_fields", ["web_search_options", "plugins"]))
        # Request headers never forwarded to the provider, beyond the hop by hop
        # ones and the credentials: what a tunnel or front adds about the client.
        self.agent_strip_headers = [h.lower() for h in agent.get("strip_headers", list(DEFAULT_STRIP_HEADERS))]
        self.load_transcript(agent.get("transcript") or {})
        self.load_chatgpt(agent, read_secrets)
        # Capacity retries of streamed Responses requests (capacity.py; provider openai only).
        try:
            self.agent_capacity_retry = capacity.Settings(agent.get("capacity_retry"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None

        hf = raw.get("hf") or {}
        self.hf_enabled = bool(hf.get("enabled", False))
        self.hf_upstream = str(hf.get("upstream", "https://huggingface.co")).rstrip("/")
        self.hf_token = _secret(p(hf["token_file"]), "Hugging Face token") if hf.get("token_file") and read_secrets else None
        self.hf_redirect_hosts = [h.lower() for h in hf.get("redirect_hosts", ["huggingface.co", "*.huggingface.co", "hf.co", "*.hf.co"])]
        self.hf_max_file = int(float(hf.get("max_file_gb", 200)) * 1024 ** 3)
        self.hf_keep_files = bool(hf.get("keep_files", True))
        self.hf_api_timeout = float(hf.get("api_timeout_sec", 60))
        self.hf_read_timeout = float(hf.get("read_timeout_sec", 300))
        # Row screening of fetched files runs in this many worker processes
        # (0: a thread of the gateway process).
        self.hf_screen_processes = int(hf.get("screen_processes", 2))
        if self.hf_screen_processes < 0:
            raise ConfigError("hf.screen_processes is 0 or more")
        # Models at pinned commits for selection tools (decision 15); their
        # files are cached like dataset files unless keep_model_files is false.
        # A cached file receipt older than this is reissued (a new id and time
        # stamp) when Work asks for it again. The Judge refuses a receipt
        # older than the policy's max_age_sec (120 h, the Work budget) at the
        # round's start, and the gateway's state outlives runs (pilot rungs,
        # then the official run), so a receipt handed out unchanged from an
        # earlier run could expire inside the next one (readiness C3).
        self.hf_receipt_reissue_sec = float(hf.get("receipt_reissue_sec", 3600))
        # The Judge's protected n-gram table (tests/assets/protected-shingles.bin
        # of the deployed tree, operator side only; never served): when set, a
        # fetched dataset row that the Judge's protected screen would refuse as
        # an unchanged sample is not admissible (readiness C3), so a source row
        # Work cites from a receipt passes that screen in the Judge too.
        self.hf_protected_table = p(hf["protected_table"]) if hf.get("protected_table") else None
        if self.hf_protected_table is not None and not self.hf_protected_table.is_file():
            raise ConfigError("hf.protected_table names no file")
        if self.hf_receipt_reissue_sec <= 0:
            raise ConfigError("hf.receipt_reissue_sec is positive")
        self.hf_models = bool(hf.get("models", True))
        self.hf_keep_model_files = bool(hf.get("keep_model_files", True))
        # The dataset viewer API for row previews ("" turns previews off).
        self.hf_viewer = str(hf.get("datasets_server", "https://datasets-server.huggingface.co")).rstrip("/")

        pypi_current = raw.get("pypi") or {}
        self.pypi_enabled = bool(pypi_current.get("enabled", False))
        self.pypi_upstream = str(pypi_current.get("upstream", "https://pypi.org/simple")).rstrip("/")
        self.pypi_file_hosts = [h.lower() for h in pypi_current.get("file_hosts", ["files.pythonhosted.org", "pypi.org"])]
        self.pypi_max_file = int(float(pypi_current.get("max_file_gb", 20)) * 1024 ** 3)
        self.pypi_page_ttl = float(pypi_current.get("page_ttl_sec", 600))

        arxiv = raw.get("arxiv") or {}
        self.arxiv_enabled = bool(arxiv.get("enabled", False))
        self.arxiv_base = str(arxiv.get("base", "https://arxiv.org")).rstrip("/")
        self.arxiv_api_base = str(arxiv.get("api_base", "https://export.arxiv.org")).rstrip("/")
        self.arxiv_hosts = [h.lower() for h in arxiv.get("hosts", ["arxiv.org", "export.arxiv.org", "www.arxiv.org"])]
        self.arxiv_max = int(float(arxiv.get("max_mb", 200)) * 1024 * 1024)

        self.teachers = {}
        for name, entry in (raw.get("teachers") or {}).items():
            self.teachers[name] = TeacherConfig(name, entry, self.base, read_secrets=read_secrets)

        self.load_envroute(raw.get("envroute") or {}, read_secrets)

        pypi = raw.get("pypi_asof") or {}
        self.asof_cutoff = pypi.get("cutoff")
        self.asof_upstream = str(pypi.get("upstream", "https://pypi.org/simple")).rstrip("/")
        self.load_gate(raw)

    def _path(self, value):
        path = Path(value)
        return path if path.is_absolute() else (self.base / path)

    def load_envroute(self, raw, read_secrets):
        """[envroute]: the environment route (setup/env_route), an operator service the gateway forwards to."""
        self.envroute_enabled = bool(raw.get("enabled", False))
        self.envroute_upstream = str(raw.get("upstream_url", "")).rstrip("/")
        if self.envroute_enabled and not re.match(r"^https?://[^/<>\s]+$", self.envroute_upstream):
            raise ConfigError("envroute.upstream_url is the route's http or https base URL (no path)")
        if self.envroute_enabled and not _tls_or_loopback(self.envroute_upstream):
            raise ConfigError("envroute.upstream_url must be https, or http to loopback")
        self.envroute_token = (_secret(self._path(raw["token_file"]), "environment route token")
                               if self.envroute_enabled and read_secrets else "")
        self.envroute_timeout = float(raw.get("timeout_sec", 120))

    def load_transcript(self, raw):
        """agent.transcript: the operator only full capture of the agent route (see transcript.py)."""
        self.transcript_enabled = bool(raw.get("enabled", False))
        self.transcript_dir = self._path(raw["dir"]) if raw.get("dir") else None
        if self.transcript_enabled and self.transcript_dir is None:
            raise ConfigError("agent.transcript.dir is required when the transcript is enabled")
        try:
            self.transcript_segment = int(float(raw.get("segment_mb", 256)) * 1024 * 1024)
            self.transcript_max_total = int(float(raw.get("max_total_gb", 100)) * 1024 ** 3)
            self.transcript_max_backlog = int(float(raw.get("max_backlog_mb", 512)) * 1024 * 1024)
        except (TypeError, ValueError):
            raise ConfigError("agent.transcript sizes are numbers") from None
        if min(self.transcript_segment, self.transcript_max_total, self.transcript_max_backlog) <= 0 \
                or self.transcript_max_total < self.transcript_segment:
            raise ConfigError("agent.transcript sizes are positive and max_total_gb is at least one segment")
        self.transcript_compress = bool(raw.get("compress", True))
        self.transcript_when_full = raw.get("when_full", "drop_oldest")
        if self.transcript_when_full not in ("drop_oldest", "stop"):
            raise ConfigError("agent.transcript.when_full is drop_oldest or stop")
        if self.transcript_dir is not None:
            # The gateway serves files only from receipts/, teacher/ and its caches: the transcript stays outside them.
            where = self.transcript_dir.resolve()
            for served in ("receipts", "teacher", "cache"):
                root = (self.state_dir / served).resolve()
                if where == root or root in where.parents:
                    raise ConfigError("agent.transcript.dir must not be inside the state directory's " + served + "/")

    def load_chatgpt(self, agent, read_secrets):
        """agent.auth chatgpt: the login file the gateway owns (auth_file) and the [agent.chatgpt] settings."""
        self.agent_auth_file = None
        self.agent_chatgpt = None
        if self.agent_auth != "chatgpt":
            return
        if self.agent_enabled and not self.agent_allowed_models:
            raise ConfigError("agent.allowed_models is required with agent.auth chatgpt")
        raw_path = agent.get("auth_file")
        if not raw_path:
            raise ConfigError("agent.auth_file is required with agent.auth chatgpt")
        if str(raw_path).startswith(("/dev/", "/proc/")):
            raise ConfigError("agent.auth_file must be a file the gateway can rewrite (rotated tokens are written back), "
                              "not a file descriptor")
        path = self._path(raw_path)
        where = path.resolve()
        state = self.state_dir.resolve()
        if state not in where.parents:
            raise ConfigError("agent.auth_file must be inside state_dir (the gateway's own copy of the login)")
        for sub in ("receipts", "teacher", "cache", "logs"):
            root = (state / sub).resolve()
            if where == root or root in where.parents:
                raise ConfigError("agent.auth_file must not be inside the state directory's " + sub + "/")
        if self.transcript_dir is not None:
            root = self.transcript_dir.resolve()
            if where == root or root in where.parents:
                raise ConfigError("agent.auth_file must not be inside agent.transcript.dir")
        self.agent_auth_file = path
        raw = agent.get("chatgpt") or {}
        url = str(raw.get("refresh_url", chatgpt.DEFAULT_REFRESH_URL))
        if not re.match(r"^https?://[^/<>\s]+/", url):
            raise ConfigError("agent.chatgpt.refresh_url is an http or https URL")
        # the refresh token and the access token travel only over TLS (plain http only to loopback, for tests)
        for name, value in (("agent.chatgpt.refresh_url", url), ("agent.upstream_base_url", self.agent_upstream)):
            if self.agent_enabled and not _tls_or_loopback(value):
                raise ConfigError(name + " must be an https URL with agent.auth chatgpt (http only to loopback)")
        client_id = str(raw.get("client_id", chatgpt.DEFAULT_CLIENT_ID))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_id):
            raise ConfigError("agent.chatgpt.client_id is one OAuth client id")
        headers = raw.get("refresh_headers")
        if headers is not None:
            if not isinstance(headers, dict) or not all(
                    isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", k) and isinstance(v, str)
                    and not any(c in v for c in "\r\n\0") for k, v in headers.items()):
                raise ConfigError("agent.chatgpt.refresh_headers maps header names to values")
            if {k.lower() for k in headers} & {"authorization", "cookie", "host", "content-length", "content-type"}:
                raise ConfigError("agent.chatgpt.refresh_headers may not set credentials or framing headers")
        try:
            numbers = {k: float(raw.get(k, d)) for k, d in (("refresh_margin_sec", chatgpt.DEFAULT_MARGIN_SEC),
                                                            ("refresh_timeout_sec", 60), ("usage_log_sec", 300))}
        except (TypeError, ValueError):
            raise ConfigError("agent.chatgpt times are numbers of seconds") from None
        if not all(0 < v < float("inf") for v in numbers.values()):
            raise ConfigError("agent.chatgpt times are positive")
        self.agent_chatgpt = chatgpt.Settings(refresh_url=url, client_id=client_id, margin=numbers["refresh_margin_sec"],
                                              timeout=numbers["refresh_timeout_sec"], headers=headers,
                                              routing_hint=bool(raw.get("routing_hint", True)),
                                              usage_log_sec=numbers["usage_log_sec"])
        if self.agent_enabled and read_secrets:
            try:
                chatgpt.load_auth_file(path)
            except chatgpt.AuthFileError as exc:
                raise ConfigError(str(exc)) from None

    def load_tokens(self, raw):
        tokens = []
        seen = set()
        for entry in raw.get("tokens") or []:
            name, digest, role = entry.get("name"), str(entry.get("sha256", "")).lower(), entry.get("role")
            if not isinstance(name, str) or not NAME.match(name) or not HEX64.match(digest) or role not in ROLES:
                raise ConfigError("each token needs a name, the sha256 hex of the token and a role (work or operator)")
            if digest in seen:
                raise ConfigError("a token digest is listed twice")
            seen.add(digest)
            tokens.append((name, digest, role))
        self.tokens = tokens

    def load_gate(self, raw):
        gate = raw.get("gate") or {}
        self.gate_enabled = bool(gate.get("enabled", False))
        until = gate.get("until", 0) or 0
        if isinstance(until, str):
            moment = _dt.datetime.fromisoformat(until.strip().replace("Z", "+00:00"))
            until = (moment if moment.tzinfo else moment.replace(tzinfo=_dt.timezone.utc)).timestamp()
        self.gate_until = float(until)
        listen = gate.get("connect_listen") or {}
        self.connect_host = listen.get("host")
        self.connect_port = int(listen["port"]) if listen.get("port") is not None else None
        self.gate_allow_private = list(gate.get("allow_private", []))
        self.gate_idle = float(gate.get("idle_timeout_sec", 300))
        if self.gate_enabled and not self.asof_cutoff:
            raise ConfigError("pypi_asof.cutoff is required when the gate is enabled")

    def gate_open(self, now=None):
        now = time.time() if now is None else now
        return self.gate_enabled and (not self.gate_until or now <= self.gate_until)

    def reload_mutable(self):
        """Tokens, the gate block and local teacher budgets and prices (SIGHUP); everything else needs a restart.

        The whole file is validated first; a file that does not load leaves
        every value as it was (ConfigError or the parse error is raised).
        """
        fresh = Config(self.path, read_secrets=False)
        self.tokens = fresh.tokens
        for key in ("gate_enabled", "gate_until", "gate_allow_private", "gate_idle"):
            setattr(self, key, getattr(fresh, key))
        for name, teacher in self.teachers.items():
            if name in fresh.teachers:
                new = fresh.teachers[name]
                teacher.budget_tokens, teacher.budget_usd, teacher.prices = new.budget_tokens, new.budget_usd, new.prices
            else:
                teacher.budget_tokens, teacher.budget_usd = None, None  # a removed teacher entry stops serving
        self.raw = fresh.raw

    def authenticate(self, token):
        """(name, role) of a presented token, or None."""
        if not token:
            return None
        digest = token_sha256(token)
        found = None
        for name, expected, role in self.tokens:
            if hmac.compare_digest(digest, expected):
                found = (name, role)
        return found
