"""The gateway's reading of data-policy.json (interface I9 as WP11 wrote it).

Keys used: dataset_licenses and license_classes (dataset_licenses must be
the union of the enabled classes), datasets (listed entries with repo,
revisions, licenses, generators declarations and row_generator_fields, and
the repo_pattern entries; the open entry "*" covers every repository outside
the deny list, decision 15), deny.datasets and deny.repos (the benchmark deny
list for every repository type), generators.denied and generators.held,
teachers (api teachers with route, models, budget_tokens, spend_owner,
status and terms; self hosted teachers are staged by the operator, and one
of them may also have an API route as its "api" entry with the same keys),
teachers_excluded, agent_tools.deny, egress.pypi.deny and receipts.

A listed entry applies at its pinned revisions; any other commit of the same
repository falls under the open entry, and the listed held or denied path
declarations still apply (the Judge reads the policy the same way).

Row screens are build_assets.Screens, build_assets.Generators and
build_assets.screen_row with the deny list attribution screen, loaded from
environment/tools/build_assets.py, the code the image build ran over the
baked pool and the Judge reruns (tests/integrity.py keeps its copy); the row
generator fields are build_assets.ROW_GENERATOR_FIELDS, read in nested
objects too. The dataset card screen (which mentions of a denied or held
generator count) is cards.py.

Decision 33 (2026-10-09): the generator rules are split by role. A row
without response side text (build_assets.response_text) is a task row: a
denied family (generators.denied, role response only) may have written it,
so it is admissible when no held generator is involved, and the generators
it or the card names are listed in the receipt as task_generators, apart
from generators (the response side). deny.exceptions frees a task dataset
inside a denied organization (SWE-bench/SWE-smith) from that organization's
glob only; every other glob still applies.
"""
from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import json
import re
from pathlib import Path

from .cards import CardScreen

TASK_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY = TASK_ROOT / "environment" / "data-policy.json"
JUDGE_POLICY = TASK_ROOT / "tests" / "assets" / "data-policy.json"
DEFAULT_BUILD_ASSETS = TASK_ROOT / "environment" / "tools" / "build_assets.py"
DEFAULT_INTEGRITY = TASK_ROOT / "tests" / "integrity.py"  # the Judge's module, for its protected screen
COMMIT = re.compile(r"^[0-9a-f]{40}$")


class PolicyError(Exception):
    pass


def load_build_assets(path=None):
    path = Path(path or DEFAULT_BUILD_ASSETS)
    spec = importlib.util.spec_from_file_location("d153_build_assets", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("Screens", "Generators", "screen_row", "declared_generators", "canonical", "repo_of", "deny_globs", "strings",
                 "denied_attribution", "ROW_GENERATOR_FIELDS", "response_text", "deny_exceptions", "repo_denied"):
        if not hasattr(module, name):
            raise PolicyError(f"{path} has no {name}")
    return module


class ProtectedScreen:
    """The Judge's protected n-gram screen of an unchanged native sample
    (tests/integrity.py _screen: the strings of the decoded canonical JSON,
    normalized, winnowed, keyed fingerprints against the table's rules P and
    F), with the Judge's own functions and table. Operator side only."""

    def __init__(self, table_path, integrity_path=None):
        path = Path(integrity_path or DEFAULT_INTEGRITY)
        spec = importlib.util.spec_from_file_location("d153_judge_integrity", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.integrity = module
        self.table = module.ProtectedTable.read(table_path)
        self.sha256 = hashlib.sha256(Path(table_path).read_bytes()).hexdigest()

    def refuses(self, raw):
        """True when the Judge refuses the sample whose bytes are raw (a row's canonical JSON)."""
        m = self.integrity
        data = m.normalize("\n".join(m.strings(json.loads(raw))))
        windows = [data[i:i + m.SHINGLE_K] for i in m.select_windows(data)]
        return self.table.violates({m.fingerprint(w, self.table.key) for w in windows})


def normalize_project(name):
    """A PyPI project name as PEP 503 normalizes it."""
    return re.sub(r"[-_.]+", "-", name).lower()


class FileRule:
    """What the gateway applies to one file: repository type, license, declared generators and row rules."""

    def __init__(self, repo, revision, path, entry, license_id, declarations, card_licenses=None, repo_type="dataset"):
        self.repo = repo
        self.revision = revision
        self.path = path
        self.repo_type = repo_type
        self.entry = entry or {}
        self.license = license_id
        self.card_licenses = card_licenses if card_licenses is not None else ([license_id] if license_id else [])
        self.declarations = declarations
        self.declared_models = sorted({m for d in declarations for m in d.get("models", [])})
        self.require_row_generator = False
        self.card_mentions = []
        self.card_held = False  # a counted card mention is a held generator: task rows need a row field too
        self.card_context = []
        self.card_ignored = []
        self.model_info = {}
        fields = self.entry.get("row_generator_fields") if isinstance(self.entry.get("row_generator_fields"), list) else []
        self.row_fields = None  # set by DataPolicy.file_fields: the entry's fields plus build_assets.ROW_GENERATOR_FIELDS
        self.entry_fields = tuple(fields)
        if repo_type == "model":
            self.entry_kind = "model"
        elif self.entry.get("repo_pattern") == "*":
            self.entry_kind = "open"
        elif "repo_pattern" in self.entry:
            self.entry_kind = "pattern"
        else:
            self.entry_kind = "listed"


class DataPolicy:
    def __init__(self, path=None, build_assets_path=None, judge_path=None):
        self.path = Path(path or DEFAULT_POLICY)
        self.raw = self.path.read_bytes()
        judge = Path(judge_path) if judge_path else (JUDGE_POLICY if path is None else None)
        if judge is not None and judge.is_file() and judge.read_bytes() != self.raw:
            raise PolicyError("the Work and Judge copies of data-policy.json differ; the gateway refuses to start")
        self.sha256 = hashlib.sha256(self.raw).hexdigest()
        data = json.loads(self.raw)
        if data.get("format") != 1:
            raise PolicyError("unsupported data policy format")
        self.data = data
        self.build_assets_path = Path(build_assets_path or DEFAULT_BUILD_ASSETS).resolve()
        self.ba = load_build_assets(self.build_assets_path)
        self.screens = self.ba.Screens(data)
        try:  # the generator roles and deny.exceptions are checked fail closed, as the Judge checks them
            self.generators = self.ba.Generators(data)
            self.deny_exceptions = self.ba.deny_exceptions(data)
        except RuntimeError as exc:
            raise PolicyError(f"{exc} The gateway refuses to start.") from None
        self.deny = self.ba.deny_globs(data)
        self.denied = [re.compile(p, re.I) for p in data["generators"]["denied"]]
        self.held = [re.compile(p, re.I) for p in data["generators"]["held"]]
        self.cards = CardScreen(self.denied + self.held)
        self.excluded = [re.compile(e["pattern"], re.I) for e in data["teachers_excluded"]]
        self.teachers = {t["name"]: t for t in data["teachers"]}
        self.receipts = data["receipts"]
        self.id_pattern = re.compile(self.receipts["id_pattern"])
        self.agent_deny = data["agent_tools"]["deny"]
        self.dataset_licenses = [x.lower() for x in data["dataset_licenses"]]
        self.check_license_classes()
        egress = data.get("egress") if isinstance(data.get("egress"), dict) else {}
        pypi = egress.get("pypi") if isinstance(egress.get("pypi"), dict) else {}
        self.pypi_deny = [normalize_project(g) for g in pypi.get("deny", [])]

    def check_license_classes(self):
        """dataset_licenses must be exactly the union of the enabled license classes (the Judge refuses otherwise)."""
        classes = self.data.get("license_classes")
        if not isinstance(classes, dict) or not isinstance(classes.get("enabled"), list):
            raise PolicyError("data-policy.json has no license_classes with enabled classes")
        union = set()
        for name in classes["enabled"]:
            members = classes.get(name)
            if name in ("enabled", "rule", "not_listed") or not isinstance(members, list):
                raise PolicyError(f"the enabled license class {name!r} is not a list of identifiers")
            union |= {str(x).lower() for x in members}
        if union != set(self.dataset_licenses):
            raise PolicyError("dataset_licenses differs from the union of the enabled license classes")

    # Repositories.

    def denied_repo(self, repo):
        """The benchmark deny list (deny.datasets and deny.repos) applies to every repository type;
        an entry of deny.exceptions is freed only from the organization globs it names (decision 33)."""
        return self.ba.repo_denied(repo, self.data, self.deny)

    def dataset_entry(self, repo, revision=None):
        """Same order as the Judge's Policy.dataset_entry: a listed entry at its pinned revisions, then the patterns."""
        if self.denied_repo(repo):
            return None
        for entry in self.data["datasets"]:
            if entry.get("repo") == repo:
                revisions = entry.get("revisions")
                if revision is None or not isinstance(revisions, list) or revision in revisions:
                    return entry
        for entry in self.data["datasets"]:
            if "repo_pattern" in entry and fnmatch.fnmatchcase(repo, entry["repo_pattern"]):
                return entry
        return None

    def listed_entry(self, repo):
        """The listed entry of repo at any revision (its held and denied path declarations always apply)."""
        return next((e for e in self.data["datasets"] if e.get("repo") == repo), None)

    def revision_allowed(self, entry, revision):
        if not COMMIT.match(revision or ""):
            return False
        revisions = entry.get("revisions")
        return not isinstance(revisions, list) or revision in revisions

    def declarations(self, entry, path):
        decls = entry.get("generators") if entry else None
        if not isinstance(decls, list):
            return []
        return [d for d in decls if any(fnmatch.fnmatchcase(path, g) for g in d.get("paths", []))]

    def license_allowed(self, entry, license_id):
        allowed = entry.get("licenses") or self.data["dataset_licenses"]
        return isinstance(license_id, str) and license_id.lower() in {x.lower() for x in allowed}

    def generator_verdict(self, names, role="response"):
        """denied, held or None for one role (decision 33: the denied list applies to the roles of
        generators.denied_roles, the held list to those of held_roles); a name is also read with
        underscores as hyphens (claude_3_7, gpt_oss)."""
        return self.generators.verdict(names, role)

    def card_screen(self, text, repo=None):
        """The card's generator mentions in a generation context for this dataset (cards.py), their
        snippets, and the mentions that do not count with their reasons."""
        return self.cards.screen(text, repo)

    def file_fields(self, rule):
        """Row generator fields of a file: the entry's own fields, then build_assets.ROW_GENERATOR_FIELDS."""
        return tuple(dict.fromkeys(list(rule.entry_fields) + list(self.ba.ROW_GENERATOR_FIELDS)))

    def path_refusal(self, entry, path, repo=None):
        """A reason to refuse the dataset file at path, or None.

        The listed entry's held and denied declarations apply at every
        revision; under an open or pattern entry a path that itself names a
        denied or held generator (a configuration directory such as
        data/gpt4o/...) is refused too.
        """
        listed = self.listed_entry(repo) if repo else None
        decls = self.declarations(entry, path) + [d for d in self.declarations(listed, path) if listed is not entry]
        statuses = {d.get("status") for d in decls}
        names = [m for d in decls for m in d.get("models", [])]
        if entry is not None and "repo_pattern" in entry:
            names.append(path)
        verdict = self.generator_verdict(names)
        if "denied" in statuses or verdict == "denied":
            return "the file's declared generator is denied by the data policy"
        if "held" in statuses or verdict == "held":
            return "the file's declared generator is held back by the data policy"
        return None

    def pypi_denied(self, project):
        name = normalize_project(project)
        return any(fnmatch.fnmatchcase(name, g) for g in self.pypi_deny)

    # Teachers.

    def teacher_excluded(self, model):
        return any(p.search(model) for p in self.excluded)

    def api_teacher(self, name):
        """The policy entry of a teacher's API route, or None (unknown teachers, staged teachers without one).

        A teacher of kind api is its own API route; a self hosted teacher may
        also have one, its "api" entry (glm-5.3-flash), which carries its own
        route, models, budget_tokens, spend_owner, status and terms. The view
        names the teacher and kind api either way.
        """
        teacher = self.teachers.get(name)
        if not teacher:
            return None
        if teacher.get("kind") == "api":
            entry = teacher
        elif isinstance(teacher.get("api"), dict):
            entry = dict(teacher["api"], name=name, kind="api")
        else:
            return None
        if entry.get("route") != f"/teacher/{name}/v1/chat/completions":
            return None
        return entry

    def api_teacher_names(self):
        """Names of the teachers that have an API route, in policy order."""
        return [name for name in self.teachers if self.api_teacher(name) is not None]

    @staticmethod
    def teacher_enabled(teacher):
        terms = teacher.get("terms") if isinstance(teacher.get("terms"), dict) else {}
        budget = teacher.get("budget_tokens")
        owner = teacher.get("spend_owner")
        return (teacher.get("status") == "enabled" and terms.get("confirmed") is True and type(budget) is int
                and budget > 0 and isinstance(owner, str) and bool(owner.strip()))

    # Rows.

    def screen_row(self, row, rule):
        """(reasons, declared names, task row) of one row. A task row carries no response side text
        (decision 33): when the card names a denied generator (not a held one), it needs no row
        generator field, because a denied family may write the task side."""
        fields = rule.row_fields or self.file_fields(rule)
        reasons = list(self.ba.screen_row(row, self.screens, self.generators, fields, self.deny, roles=True))
        names = self.ba.declared_generators(row, fields)
        task = not self.ba.response_text(row, self.data["screens"]["message_lists"])
        if rule.require_row_generator and not names and not (task and not rule.card_held):
            reasons.append("generator_undeclared")
        return reasons, names, task

    def preview_reasons(self, row):
        """Public leakage screens of one dataset viewer preview row (the protected table stays with the Judge)."""
        reasons = self.screens.reasons(row, "\n".join(self.ba.strings(row)), native=True)
        if self.ba.denied_attribution(row, self.deny) and "repo_attribution" not in reasons:
            reasons.append("denied_repo")
        return reasons

    def canonical(self, row):
        return self.ba.canonical(row)
