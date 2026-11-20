"""Image build, registry reads and image gate admission of an admitted environment.

The image (V3_PLAN.md, Architecture item 2): every admitted environment is
built from its own ``environment/`` directory (its Dockerfile and the files it
copies, after the canary step) and pushed to the operator's environment
namespace, a registry that the image gate serves as one of its upstreams.
Work's grant cannot build images, so this image, named through the gate by
digest, is the only way Work runs the environment.

Builders (``[image] builder``):

* ``command``: the operator's build command (``[image] command``, an argument
  list with the placeholders ``{context}``, ``{dockerfile}``, ``{repository}``
  and ``{tag}``), run without a shell and with only the environment variables
  ``[image] command_env`` names; it builds and pushes and prints, as its last
  stdout line, ``{"digest": "sha256:<64 hex>"}`` of what it pushed;
* ``daytona``: an unprivileged builder in a Daytona sandbox of the route's
  admission organization, which the proposer's key cannot reach
  (``aes_adapter.DaytonaBuilder``: the admission key, the builder image of
  ``[image] builder_image``). The builder sandbox gets the context and no
  credential: it builds to an image tarball without pushing (kaniko's
  ``--no-push --tar-path``), the route downloads the tarball, and the
  operator host pushes it with ``[image] push_command`` (``CommandPusher``,
  for example ``crane push``), whose registry credentials never enter a
  sandbox. Every RUN line of the environment's Dockerfile runs in the
  builder's own filesystem, with open internet, so a credential there would
  be readable by the proposer's code. INFERRED to work; not yet tried on
  Daytona.

Admission through the image gate: the route reads the pushed manifest by its
digest through the gate configuration's own upstream client (its registry
entry and credentials), checks that its bytes hash to the digest, and runs
the gate's decisions on it as a pull would meet them: the name rules of the
repository at that digest (``Policy.check_name``), the content rules of the
manifest (``Policy.check_manifest``: benchmark digests, configs and layers),
for an index every child manifest the same way, and every config and layer
blob (``Policy.check_blob``). Then the pin
``<gate host>[/<path key>]/<registry>/<repository>@<digest>`` must pass the
gate's offline reference check (``Policy.check_reference``). Any refusal
refuses the environment with the gate's rule.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field

DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_LIMIT = 4 << 20


class ImageRefused(Exception):
    def __init__(self, rule, message):
        super().__init__(message)
        self.rule = rule
        self.message = message


class ImageInfraError(RuntimeError):
    """The build or a registry read failed for a reason that is not the environment's."""


@dataclass
class BuiltImage:
    registry: str
    repository: str
    tag: str
    digest: str
    log_tail: str = ""


@dataclass
class GateResult:
    pin: str
    digest: str
    repository: str
    checked: dict = field(default_factory=dict)


class CommandBuilder:
    """The operator's build and push command (see the module text)."""

    def __init__(self, argv, *, registry, env_names=(), timeout_s=3600):
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("image.command is a list of strings")
        self.argv = list(argv)
        self.registry = registry
        self.env_names = tuple(env_names)
        self.timeout_s = timeout_s

    async def build(self, context_dir, dockerfile, repository, tag):
        values = {"context": str(context_dir), "dockerfile": str(dockerfile), "repository": f"{self.registry}/{repository}",
                  "tag": tag}
        argv = [a.format(**values) for a in self.argv]
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", *self.env_names) if k in os.environ}
        proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    stdin=asyncio.subprocess.DEVNULL, env=env)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise ImageInfraError("the image build command timed out") from None
        text = out.decode("utf-8", errors="replace")
        tail = (text + err.decode("utf-8", errors="replace"))[-4000:]
        if proc.returncode != 0:
            raise ImageRefused("build", f"the image build failed (exit {proc.returncode})") if proc.returncode == 3 \
                else ImageInfraError(f"the image build command exited {proc.returncode}")
        lines = [line for line in text.splitlines() if line.strip()]
        try:
            digest = json.loads(lines[-1])["digest"]
        except (IndexError, ValueError, KeyError, TypeError):
            raise ImageInfraError("the image build command printed no digest line") from None
        if not isinstance(digest, str) or not DIGEST.match(digest):
            raise ImageInfraError("the image build command printed no sha256 digest")
        return BuiltImage(self.registry, repository, tag, digest, tail)


def _digest_line(text):
    """The sha256 digest of the last non empty stdout line: {"digest": ...} or a reference ending @sha256:<hex>."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1]
    try:
        digest = json.loads(last)["digest"]
    except (ValueError, KeyError, TypeError):
        digest = "sha256:" + last.rsplit("@sha256:", 1)[1] if "@sha256:" in last else None
    return digest if isinstance(digest, str) and DIGEST.match(digest) else None


class CommandPusher:
    """The operator host's push of a built image tarball (``[image] push_command``).

    An argument list with the placeholders ``{tar}``, ``{repository}`` and
    ``{tag}``, run without a shell and with only the environment variables
    ``[image] push_command_env`` names (for example ``DOCKER_CONFIG``); its last
    stdout line is ``{"digest": "sha256:<64 hex>"}`` or a reference ending in
    ``@sha256:<64 hex>`` (as ``crane push`` prints).
    """

    def __init__(self, argv, *, registry, env_names=(), timeout_s=3600):
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("image.push_command is a list of strings")
        self.argv = list(argv)
        self.registry = registry
        self.env_names = tuple(env_names)
        self.timeout_s = timeout_s

    async def push(self, tar_path, repository, tag):
        values = {"tar": str(tar_path), "repository": f"{self.registry}/{repository}", "tag": tag}
        argv = [a.format(**values) for a in self.argv]
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", *self.env_names) if k in os.environ}
        proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    stdin=asyncio.subprocess.DEVNULL, env=env)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise ImageInfraError("the image push command timed out") from None
        if proc.returncode != 0:
            raise ImageInfraError(f"the image push command exited {proc.returncode}")
        digest = _digest_line(out.decode("utf-8", errors="replace"))
        if digest is None:
            raise ImageInfraError("the image push command printed no sha256 digest")
        return digest


class GateReader:
    """Manifest reads by digest through the image gate configuration's upstream client."""

    def __init__(self, gate_config):
        from image_gate.upstream import UpstreamClient
        self.client = UpstreamClient(gate_config.registries, timeout=gate_config.upstream_timeout,
                                     proxy=gate_config.upstream_proxy)

    def manifest(self, registry, repository, digest):
        from image_gate.denylist import MANIFEST_ACCEPT
        try:
            with self.client.open(registry, "GET", f"/v2/{repository}/manifests/{digest}", {"Accept": MANIFEST_ACCEPT},
                                  repository=repository) as resp:
                if resp.status != 200:
                    raise ImageInfraError(f"the registry answered {resp.status} for the pushed manifest")
                body = resp.read_all(MANIFEST_LIMIT)
                media = (resp.header("content-type") or "").split(";")[0].strip()
        except ImageInfraError:
            raise
        except Exception as exc:  # noqa: BLE001  (network and registry errors are infrastructure)
            raise ImageInfraError(f"reading the pushed manifest failed ({type(exc).__name__})") from None
        return body, media


class GateAdmission:
    def __init__(self, policy, *, gate_host, path_key=None, reader=None):
        self.policy = policy
        self.gate_host = gate_host
        self.path_key = path_key
        self.reader = reader

    @classmethod
    def from_config(cls, gate_config_path, reader=None):
        from image_gate.config import load_config
        from image_gate.policy import Denylist, Policy
        config = load_config(gate_config_path)
        denylist = Denylist.load(config.denylist)
        if not config.skip_pin_check:
            denylist.check_sources(config.pin_files)
        policy = Policy(denylist=denylist, registries=frozenset(config.registries), mode=config.mode, allow=config.allow,
                        exceptions=config.exceptions, extra_deny_globs=config.extra_deny_globs)
        if not config.public_host:
            raise ValueError("the image gate configuration names no public_host (the host Work names images by)")
        return cls(policy, gate_host=config.public_host, path_key=config.path_key, reader=reader or GateReader(config))

    def pin(self, built):
        key = f"{self.path_key}/" if self.path_key else ""
        return f"{self.gate_host}/{key}{built.registry}/{built.repository}@{built.digest}"

    def _refuse(self, decision, what):
        if not decision.allowed:
            raise ImageRefused(decision.rule or "gate", f"the image gate refuses {what}: {decision.reason or decision.rule}")

    def _manifest(self, built, digest):
        body, media = self.reader.manifest(built.registry, built.repository, digest)
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise ImageInfraError("the registry's manifest bytes do not hash to their digest")
        return body, media

    def admit(self, built):
        from image_gate.refs import split_name
        name = split_name(f"{built.registry}/{built.repository}")
        checked = {"manifests": 0, "blobs": 0}

        def manifest_rules(digest, body):
            self._refuse(self.policy.check_name(name, digest, "manifest"), f"the manifest {digest[:19]}")
            self._refuse(self.policy.check_manifest(name, digest, body, False), f"the manifest {digest[:19]}")
            checked["manifests"] += 1
            data = json.loads(body)
            blobs = []
            if isinstance(data.get("config"), dict):
                blobs.append(data["config"].get("digest"))
            blobs += [layer.get("digest") for layer in data.get("layers") or () if isinstance(layer, dict)]
            for blob in blobs:
                if not isinstance(blob, str) or not DIGEST.match(blob):
                    raise ImageRefused("manifest-invalid", "the manifest names a blob without a sha256 digest")
                self._refuse(self.policy.check_name(name, blob, "blob"), f"the blob {blob[:19]}")
                self._refuse(self.policy.check_blob(name, blob), f"the blob {blob[:19]}")
                checked["blobs"] += 1
            return data

        body, media = self._manifest(built, built.digest)
        data = manifest_rules(built.digest, body)
        if media in INDEX_TYPES or isinstance(data.get("manifests"), list):
            for child in data.get("manifests") or ():
                digest = child.get("digest") if isinstance(child, dict) else None
                if not isinstance(digest, str) or not DIGEST.match(digest):
                    raise ImageRefused("manifest-invalid", "an index entry names no sha256 digest")
                child_body, _ = self._manifest(built, digest)
                manifest_rules(digest, child_body)
        pin = self.pin(built)
        found = self.policy.check_reference(pin, [self.gate_host], self.path_key)
        if found.get("decision") != "allowed" or not found.get("through_gate"):
            raise ImageRefused(found.get("rule") or "gate", "the image gate refuses the pin")
        return GateResult(pin=pin, digest=built.digest, repository=f"{built.registry}/{built.repository}", checked=checked)


def repository_name(namespace, chain_id):
    """The environment image's repository in the operator's namespace (no benchmark name can be in it)."""
    return f"{namespace.strip('/')}/env-{hashlib.sha256(chain_id.encode()).hexdigest()[:16]}"
