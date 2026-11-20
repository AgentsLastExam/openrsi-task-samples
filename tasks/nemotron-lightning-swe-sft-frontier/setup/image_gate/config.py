"""Gate configuration: a local operator file (TOML, or JSON), never committed.

Host names, credentials and paths live only in that file; the code is host
agnostic. Secret files (registry passwords or tokens, the optional path key)
must not be readable by group or others.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .refs import HOST_RE
from .upstream import RegistryConfig

HERE = Path(__file__).resolve().parent
TASK_ROOT = HERE.parents[1]
DEFAULT_DENYLIST = HERE / "denylist.json"
DEFAULT_PINS = {
    "images_json": TASK_ROOT / "tests" / "assets" / "images.json",
    "exceptions_json": TASK_ROOT / "environment" / "swebench" / "images.json",
    "splits_json": TASK_ROOT / "tests" / "assets" / "splits.json",
}
PATH_KEY_RE = re.compile(r"^[a-z0-9]{16,64}$")


class ConfigError(ValueError):
    pass


@dataclass
class GateConfig:
    registries: dict[str, RegistryConfig]
    log_path: Path
    listen_host: str = "127.0.0.1"
    listen_port: int = 5000
    public_host: str | None = None
    enforce_host: bool = False
    tls_cert: str | None = None
    tls_key: str | None = None
    path_key: str | None = field(default=None, repr=False)
    mode: str = "denylist"
    allow: tuple[str, ...] = ()
    exceptions: bool = True
    extra_deny_globs: tuple[str, ...] = ()
    denylist: Path = DEFAULT_DENYLIST
    pin_files: dict[str, Path] = field(default_factory=lambda: dict(DEFAULT_PINS))
    skip_pin_check: bool = False
    manifest_cache_dir: Path | None = None
    trust_forwarded: bool = False
    upstream_timeout: float = 60.0
    upstream_proxy: str | None = None
    max_connections: int = 64
    max_manifest_bytes: int = 4 << 20

    def __post_init__(self) -> None:
        if not self.registries:
            raise ConfigError("no upstream registries configured")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ConfigError("tls_cert and tls_key go together")
        if self.public_host is not None and not HOST_RE.match(self.public_host):
            raise ConfigError("public_host must be a bare host name")
        if self.enforce_host and not self.public_host:
            raise ConfigError("enforce_host needs public_host")
        if self.path_key is not None and not PATH_KEY_RE.match(self.path_key):
            raise ConfigError("the path key must be 16 to 64 lower case letters or digits")


def read_secret(path: str | Path) -> str:
    """A secret file's stripped content; refused when group or others can
    read it (as ssh refuses a world readable key)."""
    path = Path(path)
    info = path.stat()
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ConfigError(f"{path}: secret file must not be readable by group or others (chmod 600)")
    value = path.read_text().strip()
    if not value:
        raise ConfigError(f"{path}: secret file is empty")
    return value


def _load(path: Path) -> dict[str, Any]:
    text = path.read_bytes()
    if path.suffix == ".json":
        return json.loads(text)
    try:
        import tomllib
    except ModuleNotFoundError as error:  # Python < 3.11
        raise ConfigError("TOML configs need Python 3.11 or later; use a .json config") from error
    return tomllib.loads(text.decode())


def _path(base: Path, value: Any) -> Path | None:
    if value in (None, ""):
        return None
    candidate = Path(os.path.expanduser(str(value)))
    return candidate if candidate.is_absolute() else (base / candidate)


def load_config(path: str | Path, **overrides: Any) -> GateConfig:
    path = Path(path).resolve()
    data = _load(path)
    base = path.parent
    gate = dict(data.get("gate") or {})
    upstream = dict(data.get("upstream") or {})
    registries: dict[str, RegistryConfig] = {}
    for key, entry in (upstream.get("registries") or {}).items():
        username = entry.get("username")
        if entry.get("username_file"):
            username = read_secret(_path(base, entry["username_file"]))  # type: ignore[arg-type]
        password = None
        if entry.get("password_file"):
            password = read_secret(_path(base, entry["password_file"]))  # type: ignore[arg-type]
        ca_file = _path(base, entry.get("ca_file"))
        registries[key] = RegistryConfig(
            key=key,
            endpoint=entry["endpoint"],
            username=username or None,
            password=password,
            require_auth=bool(entry.get("require_auth", False)),
            token_hosts=tuple(entry.get("token_hosts") or ()),
            ca_file=str(ca_file) if ca_file else None,
        )
    listen = str(gate.get("listen") or "127.0.0.1:5000")
    host, _, port = listen.rpartition(":")
    host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not port.isdigit():
        raise ConfigError("gate.listen must be host:port ([address]:port for IPv6)")
    path_key = read_secret(_path(base, gate["path_key_file"])) if gate.get("path_key_file") else None  # type: ignore[arg-type]
    pins = dict(DEFAULT_PINS)
    for key in DEFAULT_PINS:
        if gate.get(key):
            pins[key] = _path(base, gate[key])  # type: ignore[assignment]
    log_path = _path(base, gate.get("log"))
    if log_path is None:
        raise ConfigError("gate.log (the pull log path) is required")
    values: dict[str, Any] = dict(
        registries=registries,
        log_path=log_path,
        listen_host=host or "127.0.0.1",
        listen_port=int(port),
        public_host=gate.get("public_host") or None,
        enforce_host=bool(gate.get("enforce_host", False)),
        tls_cert=str(_path(base, gate.get("tls_cert"))) if gate.get("tls_cert") else None,
        tls_key=str(_path(base, gate.get("tls_key"))) if gate.get("tls_key") else None,
        path_key=path_key,
        mode=str(gate.get("mode") or "denylist"),
        allow=tuple(gate.get("allow") or ()),
        exceptions=bool(gate.get("exceptions", True)),
        extra_deny_globs=tuple(gate.get("extra_deny_globs") or ()),
        denylist=_path(base, gate.get("denylist")) or DEFAULT_DENYLIST,
        pin_files=pins,
        skip_pin_check=bool(gate.get("skip_pin_check", False)),
        manifest_cache_dir=_path(base, gate.get("manifest_cache")),
        trust_forwarded=bool(gate.get("trust_forwarded", False)),
        upstream_timeout=float(upstream.get("timeout") or 60.0),
        upstream_proxy=upstream.get("proxy") or None,
        max_connections=int(upstream.get("max_connections") or 64),
    )
    values.update(overrides)
    return GateConfig(**values)
