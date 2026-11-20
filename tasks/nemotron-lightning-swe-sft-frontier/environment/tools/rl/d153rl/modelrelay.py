"""The Pi relay: an agent inside a task sandbox reaches a model server in Work.

A Work sandbox has network none, so Pi (or any agent in the sandbox) cannot
open a connection to the server that serves the policy (the Miles router, a
vLLM or SGLang server). The d153 model relay (protocol d153r/2, the
``d153nel.relay`` library the Judge uses for OpenHands) carries the HTTP bytes
instead: ``relayd`` listens on ``127.0.0.1:<port>`` inside the sandbox and
writes each request as frames to its exec's output; the channel in this
process reads them through the broker's exec API, sends the request to the
server and puts the answer back.

The relay accepts only ``POST /s/<sid>/...`` (``relayd`` answers ``GET
/health`` itself and refuses anything else), so the agent's base URL in the
sandbox is ``http://127.0.0.1:<port>/s/<sid><path>``, where ``<path>`` is the
path of the server URL (``/v1`` for an OpenAI compatible server). The Judge's
channel forwards the request target unchanged to the NeMo Evaluator proxy,
which serves sessions under ``/s/<sid>``. A model server in Work has no
sessions, so ``ModelRouteChannel`` (``mode = "strip"``) removes ``/s/<sid>``
and forwards only the model endpoints under ``<path>`` (by default
``<path>/chat/completions``, ``<path>/completions`` and ``<path>/responses``)
to the server; any other target, a percent encoded dot, slash or backslash
included, is answered 404 here and never reaches the server, so a server's
own POST endpoints (an SGLang server's or router's weight updates, worker
changes, cache flush or abort) stay out of a sandbox's reach. A strip route
therefore needs a path (``http://host:port/v1``). ``mode = "session"`` keeps
the Judge's behaviour (the target as sent, to a proxy that serves sessions).

The channel reads every response whole before it sends it down, so a
streamed answer (server sent events) reaches the agent at once when it ends;
OpenAI compatible clients accept that. Standard library only; ``d153nel`` is
imported on first use.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_PORT = 24680           # relayd's port inside the sandbox
DEFAULT_SID = "d153"           # the session of every Work sandbox (hex, as relayd requires)
MODES = ("strip", "session")
SID_RE = re.compile(r"^[a-f0-9]{1,64}$")
NOT_FOUND_BODY = b'{"error":"not found: the relay forwards only the model endpoints"}'
# The model endpoints a strip route forwards, below the server URL's path.
ENDPOINTS = ("/chat/completions", "/completions", "/responses")
ENDPOINT_RE = re.compile(r"(/[A-Za-z0-9._~-]+)+")
# Percent encoded ".", "/" and "\" (and a raw backslash): never in a model
# endpoint, and a server that decodes them could see another path.
_ENCODED = re.compile(r"%2e|%2f|%5c|\\", re.IGNORECASE)


class RelayConfigError(ValueError):
    """A model URL, port or session the relay cannot use."""


@dataclass(frozen=True)
class ModelRoute:
    """Where the relay sends a sandbox's model calls in this process's network."""

    host: str
    port: int
    path: str          # "/v1" style (a strip route), "" (a session proxy); no trailing slash
    mode: str = "strip"
    endpoints: tuple = ENDPOINTS

    @classmethod
    def parse(cls, url: str, mode: str = "strip", endpoints=ENDPOINTS) -> "ModelRoute":
        """``http://host:port/path`` (strip) or ``http://host:port`` (session);
        https is refused (the relay speaks plain HTTP/1.1 to a server on
        Work's own network)."""
        if mode not in MODES:
            raise RelayConfigError(f"relay mode must be one of {MODES}, got {mode!r}")
        endpoints = tuple(endpoints or ())
        if not endpoints or not all(isinstance(e, str) and ENDPOINT_RE.fullmatch(e)
                                    and "/../" not in e + "/" and "/./" not in e + "/" for e in endpoints):
            raise RelayConfigError(f"relay endpoints must be plain paths like /chat/completions, got {endpoints!r}")
        parts = urlsplit(str(url or ""))
        if parts.scheme != "http" or not parts.hostname:
            raise RelayConfigError(f"the model URL must be http://host:port/path, got {url!r}")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise RelayConfigError(f"the model URL must carry no query, fragment or credentials: {url!r}")
        port = parts.port or 80
        path = parts.path.rstrip("/")
        if path and not re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", path):
            raise RelayConfigError(f"the model URL path {path!r} is not a plain path")
        if mode == "session" and path:
            raise RelayConfigError("a session proxy URL has no path (the target is forwarded as sent)")
        if mode == "strip" and not path:
            raise RelayConfigError(f"the model URL needs the path of its API, like http://host:port/v1, got {url!r} "
                                   "(the relay forwards only the model endpoints below that path)")
        return cls(parts.hostname, port, path, mode, endpoints)

    @property
    def proxy_url(self) -> str:
        """The ``http://host:port`` the channel connects to."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    def sandbox_base_url(self, port: int = DEFAULT_PORT, sid: str = DEFAULT_SID) -> str:
        """The base URL an agent inside the sandbox uses."""
        check_session(port, sid)
        return f"http://127.0.0.1:{port}/s/{sid}{self.path}"

    def forward_target(self, target: str, sid: str) -> str | None:
        """The target sent to the server for a sandbox request target, or None
        when the request must not reach it (another session, or anything but
        one of the model endpoints below the server URL's path)."""
        prefix = f"/s/{sid}"
        if not target.startswith(prefix):
            return None
        if self.mode == "session":
            return target
        rest = target[len(prefix):]
        path_only = rest.split("?", 1)[0]
        if not self.path or _ENCODED.search(path_only):
            return None
        if path_only not in {self.path + endpoint for endpoint in self.endpoints}:
            return None
        return rest


def check_session(port: int, sid: str) -> None:
    if type(port) is not int or not 1024 <= port <= 65535:
        raise RelayConfigError(f"the relay port must be an integer in 1024..65535, got {port!r}")
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        raise RelayConfigError(f"the relay session must be 1 to 64 lowercase hex digits, got {sid!r}")


def tools_dir() -> Path:
    """``/opt/task-tools`` in the image (``environment/tools`` in the
    repository): the directory that holds ``d153nel`` and ``rl/d153rl``."""
    return Path(__file__).resolve().parents[2]


def import_d153nel(name: str):
    """``d153nel.<name>`` from the tools directory beside this package."""
    import importlib

    root = str(tools_dir())
    if root not in sys.path:
        sys.path.append(root)
    return importlib.import_module(f"d153nel.{name}")


_CHANNEL: type | None = None


def channel_class() -> type:
    """``ModelRouteChannel``: d153nel's ``RelayChannel`` with the request
    rewritten for a model server (built on first use)."""
    global _CHANNEL
    if _CHANNEL is not None:
        return _CHANNEL
    channel = import_d153nel("relay.channel")
    frames = import_d153nel("relay.frames")

    class ModelRouteChannel(channel.RelayChannel):
        """``RelayChannel`` whose proxy request goes to ``route``: the target
        without ``/s/<sid>`` and a ``Host`` line naming the server."""

        route: ModelRoute | None = None

        async def _http(self, req) -> tuple:
            route = self.route
            if route is None or route.mode == "session":
                return await super()._http(req)
            target = route.forward_target(req.target, self.sid)
            if target is None:
                self.counts["route_refused"] += 1
                status = "HTTP/1.1 404 Not Found"
                lines = ["content-type: application/json", f"content-length: {len(NOT_FOUND_BODY)}"]
                return status, lines, NOT_FOUND_BODY
            host = route.proxy_url.split("//", 1)[1]
            headers = [f"Host: {host}" if frames.header_name(line) == "host" else line for line in req.headers]
            forwarded = frames.Request(req.rid, req.method, target, req.version, headers, req.body)
            return await super()._http(forwarded)

    ModelRouteChannel.__module__ = __name__
    ModelRouteChannel.__qualname__ = "ModelRouteChannel"
    _CHANNEL = ModelRouteChannel
    return _CHANNEL


async def launch(broker, env_id: str, route: ModelRoute, *, port: int = DEFAULT_PORT, sid: str = DEFAULT_SID,
                 **options):
    """Install relayd in the sandbox, start it on ``port`` and return the
    channel (the caller runs ``channel.run()`` as a task and may ``await
    channel.wait_ready()``). ``options`` go to ``RelayChannel`` (``python``,
    ``relayd``, ``run_dir``, ``on_fault`` ...)."""
    check_session(port, sid)
    cls = channel_class()
    channel = cls(broker, env_id, None, route.proxy_url, sid, port=port, **options)
    channel.route = route
    await channel.install()
    channel._reset(await channel._start_relayd())
    return channel


__all__ = ["DEFAULT_PORT", "DEFAULT_SID", "ENDPOINTS", "MODES", "ModelRoute", "RelayConfigError", "channel_class",
           "check_session", "import_d153nel", "launch", "tools_dir"]
