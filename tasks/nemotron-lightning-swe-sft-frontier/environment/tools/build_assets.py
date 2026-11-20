"""Public build time acquisition and deterministic source screening (d153 v2).

Runs once in the image build. It downloads the base model and the eight baked
NVIDIA datasets at their pinned revisions, applies the screens of
data-policy.json to every row, and writes

* /opt/assets/pool/<dataset>/<configuration>/<split>.jsonl, one canonical
  {"source": ..., "record": row} line per admissible row;
* /opt/assets/source-index.sqlite, table rows with the row identity, repo
  attribution, canonical row sha256, license, declared generators and the
  byte offset of the row's pool line;
* /opt/assets/pool-report.json, per dataset, configuration and split: rows
  read, rows kept and rows dropped per reason, including the rows of each of
  the 12 benchmark repositories, recomputed from the pinned files;
* /opt/assets/dev/instances.jsonl, the 50 public mini rows.

Rows the Judge's protected n-gram screen refuses as unchanged samples are left
out too (reason protected_text): their sha256 are listed in
pool-excluded.json, which the operator writes with the Judge's own screen
(setup/gen_pool_exclusions.py over the previous image's pool; the table
itself never enters the image). Readiness C3 measured that screen refusing
60 of the 36711 nano_v3 rows of Nemotron-SWE-v1 r2e_gym alone.

Screens (DV2 5.2 and 5.3, D28): rows attributed to any of the 12 SWE-bench
Verified repositories, rows containing their instance ids, diff path
signatures, the benchmark canary, or Terminal-Bench 2.1 task names in
statement positions are dropped, and so are unattributed rows with GitHub
URLs or owner/name identifiers of those repositories (DESIGN C5); rows of a
configuration or split whose declared generator is held (Qwen3.8) or denied
(GPT including GPT-OSS, Claude), and rows whose own generator field names
such a model, are left out. The Judge reruns the same screens on every
sample (tests/integrity.py keeps the Judge's copy of this code) and adds
the protected n-gram screen, whose table Work never sees.

control.py imports the screen helpers from this module, and the egress
gateway applies Screens, Generators and screen_row (with the deny list
attribution screen of deny_globs) to every row of a file Work fetches from
any open dataset (data-policy.json egress.hf_datasets).

The datasets are pooled in parallel, one fresh process per dataset
(``POOL_JOBS`` at a time, the largest submitted first), each with its own
pool directory, Hugging Face datasets cache and source index part; the parts
are merged into the source index in the sources.json order with their rows
in insertion order, and the report is assembled the same way. The outputs
therefore do not depend on which dataset finishes first: every pool line,
every index row and the report equal those of a sequential build in that
order (the per split code, pool_split, is unchanged).

JSON lines files are read natively (read_json_lines: json.loads per line,
one batch at a time) and parquet files through the datasets streaming
loader. The batches and the typing of the rows are those of the datasets
4.0.0 JSON loader, so every row it could read is unchanged; a batch whose
columns pyarrow cannot type (a string in one row and a list in another, as
in the Responses style input of Nemotron-RL-Agentic-SWE-Pivot-v1) keeps its
rows as parsed instead of failing the build. setup/preflight_assets.py
reads the first batch of every pinned file through the same code.
"""
import concurrent.futures
import datetime
import fnmatch
import hashlib
import itertools
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import sqlite3

ASSETS = Path("/opt/assets")
TOOLS = Path("/opt/task-tools")
# Worker processes of the pool build. Its time is bounded by the largest
# dataset (Open-SWE-Traces, about 40 percent of the 108 GB of pinned files and
# more of the pool, INFERRED from the pinned file listings), so three workers
# reach that bound while keeping the concurrent Hugging Face streams few.
POOL_JOBS = 3
TABLE = ("CREATE TABLE rows (dataset TEXT, revision TEXT, configuration TEXT, split TEXT, row_id TEXT, "
         "repo TEXT, row_sha256 TEXT, license TEXT, generator TEXT, pool_file TEXT, offset INTEGER, length INTEGER, "
         "PRIMARY KEY(dataset,revision,configuration,split,row_id))")
# The Judge refuses a sample larger than 16 MiB (tests/integrity.py MAX_SAMPLE:
# sample_size), so a row whose unchanged sample (its canonical JSON) is larger
# could never be cited unchanged; the build leaves it out (reason sample_size).
# Readiness C4: 40 rows of the pinned pool, up to 98 MiB.
SAMPLE_MAX = 16 * 1024 * 1024


_EXCLUDED = {}


def excluded_rows(path=None):
    """The row sha256 values of pool-excluded.json (format 1), read once per
    process; none where the file is absent (tests, setup/preflight_assets.py
    on the host). The image always has it (Dockerfile COPY), and
    ``build.py check-context --official`` requires it complete and current."""
    path = Path(path or TOOLS / "pool-excluded.json")
    key = str(path)
    if key not in _EXCLUDED and not path.is_file():
        return frozenset()
    if key not in _EXCLUDED:
        data = json.loads(path.read_text())
        rows = data.get("rows") if isinstance(data, dict) and data.get("format") == 1 else None
        if not isinstance(rows, list) or not all(isinstance(r, str) and re.fullmatch(r"[0-9a-f]{64}", r) for r in rows):
            raise RuntimeError("pool-excluded.json is malformed")
        _EXCLUDED[key] = frozenset(rows)
    return _EXCLUDED[key]


def load_policy(path=None):
    policy = json.loads(Path(path or TOOLS / "data-policy.json").read_text())
    if policy.get("format") != 1:
        raise RuntimeError("Unsupported data policy format.")
    return policy


def canonical(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def strings(value):
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))


def repo_of(row):
    if not isinstance(row, dict):
        return ""
    for container in [row, row.get("metadata", {}), row.get("source", {})]:
        if isinstance(container, dict):
            for key in ["repo", "repository", "repo_name"]:
                value = container.get(key)
                if isinstance(value, str):
                    return value.removeprefix("https://github.com/").removesuffix(".git").strip("/")
    return ""


# Row fields that name the model which generated a row. They are read at the
# top level and in nested objects up to three levels deep (metadata.model,
# metadata.teacher_model.name, info.generator); lists such as message turns
# are not searched, so a model named inside a conversation is not a
# declaration. tests/integrity.py keeps the same list and function.
ROW_GENERATOR_FIELDS = ("generator", "generating_model", "model", "model_name", "source_model", "teacher", "teacher_model",
                        "teacher_models", "original_teacher", "generator_model", "generated_by", "model_id", "models", "llm")
ROW_GENERATOR_DEPTH = 3
# Objects that datasets often store as a JSON string column (metadata of
# Open-SWE-Traces and Nemotron-Post-Training); read when at most 64 KiB.
ROW_METADATA_KEYS = ("metadata", "meta", "meta_info", "info", "extra_info", "_metadata", "generation", "generation_info",
                     "provenance", "source_info")
# Decision 33 (2026-10-09): the generator of the task side of a row (issue
# text, problem statement, repository, bug injection, tests, task metadata) is
# declared apart from the generator of its response side. These fields name
# the task side; declared_generators never reads inside them, and
# declared_task_generators reads only them (same depth rule).
TASK_GENERATOR_FIELDS = ("task_generator", "task_generators")
# The two roles of generators.denied_roles and generators.held_roles; a policy
# without those keys applies both lists to both roles.
GENERATOR_ROLES = ("task", "response")
# A row carries response side text when a message list holds a turn of
# another role than these, or a response field holds a value; only a row
# without response side text can be a task row (decision 33). Whole text
# fields (text, content) may hold a response, so they count as response side.
# The walk is fail closed (review of decision 33): it reads every depth and
# every list, a role or from key with another role anywhere (a conversation
# under any key), a message list that is not a list of objects (a
# conversation kept as a string), a key with a word of RESPONSE_KEY_WORDS or
# one of RESPONSE_FIELDS, strings that hold a JSON array or object (read as
# rows), and chat template markers of an assistant turn in any string; a row
# beyond the walk's bounds counts as a response row.
TASK_SIDE_ROLES = ("user", "human", "system", "developer", "tool", "function", "ipython", "observation", "environment")
RESPONSE_FIELDS = ("response", "responses", "output", "outputs", "completion", "completions", "answer", "answers",
                   "chosen", "rejected", "assistant", "generation", "generations", "target", "targets", "solution",
                   "reasoning", "rationale", "text", "content", "model_patch")
RESPONSE_KEY_WORDS = frozenset(("response", "responses", "output", "outputs", "completion", "completions", "answer",
                                "answers", "chosen", "rejected", "assistant", "assistants", "generation", "generations",
                                "generated", "target", "targets", "solution", "solutions", "reasoning", "rationale",
                                "rationales", "prediction", "predictions", "predicted", "pred", "preds", "trajectory",
                                "trajectories", "traj", "trajs", "conversation", "conversations", "dialog", "dialogs",
                                "dialogue", "dialogues", "transcript", "transcripts", "rollout", "rollouts", "reply",
                                "replies", "thought", "thoughts", "thinking", "chat", "chats", "turns", "history"))
# Body keys of a task side turn (its own text is task side, read only for markers and nested turns).
TURN_BODY_KEYS = ("content", "value", "text", "parts")
CHAT_MARKERS = re.compile(r"(?m)<\|im_start\|>\s*assistant|<\|assistant\|>|<\|start_header_id\|>\s*assistant"
                          r"|<start_of_turn>\s*model|\[/INST\]|^\s*(?:Assistant|ASSISTANT)\s*:|^#{2,}\s*Response\s*:")
RESPONSE_WALK_DEPTH = 16
RESPONSE_WALK_NODES = 1_000_000
RESPONSE_JSON_MAX = 16 * 1024 * 1024


def declared_generators(row, fields=ROW_GENERATOR_FIELDS):
    names = []
    if not isinstance(row, dict):
        return names
    wanted = set(fields)
    stack = [(row, 0)]
    while stack:
        container, depth = stack.pop(0)
        for key, value in container.items():
            # A task generator field (TASK_GENERATOR_FIELDS) is not a wanted key of
            # the response side, so its names (a string or a list) are not read
            # here; an object under it is read like any nested object (fail
            # closed: generator fields inside it count for the response side too).
            if key in wanted:
                if isinstance(value, str):
                    names.append(value)
                elif isinstance(value, (list, dict)):
                    names.extend(s for s in strings(value) if len(s) <= 256)
            elif depth < ROW_GENERATOR_DEPTH:
                if isinstance(value, str) and key in ROW_METADATA_KEYS and value[:1] == "{" and len(value) <= 65536:
                    try:
                        value = json.loads(value)
                    except (ValueError, RecursionError):
                        value = None
                if isinstance(value, dict):
                    stack.append((value, depth + 1))
    return names


def declared_task_generators(row):
    """Generator names a row declares for its task side (TASK_GENERATOR_FIELDS, nested objects included)."""
    return declared_generators(row, TASK_GENERATOR_FIELDS)


def _key_words(key):
    return re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower())


def _filled(value):
    return value not in (None, "", [], {}) and not (isinstance(value, str) and not value.strip())


def response_text(row, message_lists=("messages", "conversations", "conversation", "trajectory", "chat")):
    """True when the row carries response side text (decision 33); a row
    without any is a task row. Fail closed (see TASK_SIDE_ROLES above): at any
    depth and in every list, a turn (an object with a role or from key) whose
    role is not a task side role, a message list (message_lists) that is not a
    list of objects, a filled value under a key that is one of RESPONSE_FIELDS
    or has a word of RESPONSE_KEY_WORDS, the same inside strings that hold a
    JSON array or object, a chat template marker of an assistant turn in any
    string, or a row beyond RESPONSE_WALK_DEPTH or RESPONSE_WALK_NODES."""
    if not isinstance(row, dict):
        return True
    lists = set(message_lists)
    generator_keys = set(ROW_GENERATOR_FIELDS) | set(TASK_GENERATOR_FIELDS)
    stack = [(row, 0, False)]  # (value, depth, inside the body of a task side turn)
    nodes = 0
    while stack:
        value, depth, body = stack.pop()
        nodes += 1
        if depth > RESPONSE_WALK_DEPTH or nodes > RESPONSE_WALK_NODES:
            return True
        if isinstance(value, str):
            if CHAT_MARKERS.search(value):
                return True
            if value.lstrip()[:1] in ("[", "{") and len(value) <= RESPONSE_JSON_MAX:
                try:
                    parsed = json.loads(value)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    stack.append((parsed, depth + 1, body))
            continue
        if isinstance(value, list):
            stack.extend((item, depth + 1, body) for item in value)
            continue
        if not isinstance(value, dict):
            continue
        turn = "role" in value or "from" in value
        if turn and value.get("role", value.get("from")) not in TASK_SIDE_ROLES:
            return True
        for key, item in value.items():
            if not isinstance(key, str):
                return True
            if key in lists:
                if isinstance(item, str) and _filled(item):
                    try:
                        item = json.loads(item)
                    except (ValueError, RecursionError):
                        return True  # a conversation kept in another serialization
                if _filled(item) and (not isinstance(item, list) or not all(isinstance(m, dict) for m in item)):
                    return True
                stack.append((item, depth + 1, False))
                continue
            if turn and key in TURN_BODY_KEYS:  # a task side turn's own text: markers and nested turns only
                stack.append((item, depth + 1, True))
                continue
            if not body and key not in generator_keys and _filled(item) and (
                    key in RESPONSE_FIELDS or not RESPONSE_KEY_WORDS.isdisjoint(_key_words(key))):
                return True
            stack.append((item, depth + 1, body))
    return False


def statement_texts(row, screens):
    texts = []
    if not isinstance(row, dict):
        return texts
    containers = [row] + [v for v in row.values() if isinstance(v, dict)]
    for container in containers:
        for key in screens["statement_fields"]:
            value = container.get(key)
            if isinstance(value, str):
                texts.append(value)
        for key in screens["message_lists"]:
            messages = container.get(key)
            if isinstance(messages, list):
                for message in messages:
                    if isinstance(message, dict) and message.get("role", message.get("from")) in {"user", "human"}:
                        texts.extend(strings(message.get("content", message.get("value", ""))))
                        break
    return texts


class Screens:
    """Instance and repo level screens; the same rules as tests/integrity.py Screens."""

    def __init__(self, policy):
        s = policy["screens"]
        repos = s["benchmark_repos"]
        self.repos = set(repos)
        ids = "|".join(re.escape(r.replace("/", "__")) for r in repos)
        names = "|".join(re.escape(r) for r in repos)
        self.instance = re.compile(r"(?<![\w.-])(?:%s)-\d+(?!\w)" % ids)
        self.url = re.compile(r"(?i)github\.com[/:](?:%s)(?![\w-]|\.(?!git\b)\w)" % names)
        self.ident = re.compile(r"(?i)(?<![\w./-])(?:%s)(?![\w/-]|\.\w)" % names)
        self.diff = re.compile(r"(?m)^(?:diff --git a/|--- a/|\+\+\+ b/)(?:%s)" % "|".join(re.escape(p) for p in s["diff_path_prefixes"]))
        tb = [n for n in s["terminal_bench_tasks"] if "-" in n]
        self.tb = re.compile(r"(?<![\w-])(?:%s)(?![\w-])" % "|".join(re.escape(n) for n in sorted(tb, key=len, reverse=True))) if tb else None
        self.canaries = [g.lower() for g in s["canary_guids"]]
        self.screens = s

    def reasons(self, row, text, native=False):
        found = []
        attributed = repo_of(row)
        if attributed in self.repos:
            found.append("repo_attribution")
        if any(g in text.lower() for g in self.canaries):
            found.append("canary")
        if self.instance.search(text):
            found.append("instance_id")
        # The URL and owner/name screens apply to unattributed rows and to
        # every changed or generated sample (DESIGN C5). An unchanged native
        # row that is attributed to another repository cites these projects
        # in passing (code comments, CI scripts, docs tooling), which is not
        # benchmark material.
        if not (native and attributed):
            if self.url.search(text):
                found.append("repo_url")
            if self.ident.search(text):
                found.append("repo_identifier")
        if self.diff.search(text):
            found.append("diff_path")
        if self.tb is not None and any(self.tb.search(t) for t in statement_texts(row, self.screens)):
            found.append("terminal_bench_statement")
        return found


def generator_roles(gens, key):
    """generators.denied_roles or held_roles (decision 33): both roles when absent; the same fail closed rule
    as the Judge's Policy._generator_roles (the response side always, no other role, no repeats)."""
    value = gens.get(key, list(GENERATOR_ROLES))
    if not isinstance(value, list) or not value or not set(value) <= set(GENERATOR_ROLES) \
            or "response" not in value or len(set(value)) != len(value):
        raise RuntimeError("Malformed data policy generators: " + key + " must list response and may list task.")
    return frozenset(value)


class Generators:
    """Generator screen of DV2 D28: denied GPT and Claude, held Qwen3.8, undeclared passes.

    Since decision 33 each list applies to the roles that
    generators.denied_roles and generators.held_roles name: the denied
    families may write the task side of a row (role task) but never its
    response side (role response); held generators stay held on both."""

    def __init__(self, policy):
        gens = policy["generators"]
        self.denied = [re.compile(p, re.I) for p in gens["denied"]]
        self.held = [re.compile(p, re.I) for p in gens["held"]]
        self.denied_roles = generator_roles(gens, "denied_roles")
        self.held_roles = generator_roles(gens, "held_roles")
        self.datasets = {d["repo"]: d for d in policy["datasets"] if "repo" in d}

    def verdict(self, names, role="response"):
        names = [n for name in names for n in dict.fromkeys((name, name.replace("_", "-")))]  # claude_3_7, gpt_oss
        if role in self.denied_roles and any(p.search(n) for n in names for p in self.denied):
            return "denied"
        if role in self.held_roles and any(p.search(n) for n in names for p in self.held):
            return "held"
        return None

    def declarations(self, dataset, configuration, split):
        entry = self.datasets.get(dataset, {})
        decls = entry.get("generators") if isinstance(entry.get("generators"), list) else []
        return [d for d in decls if d["configuration"] in {configuration, "*"} and d["split"] in {split, "*"}]

    def split_verdict(self, dataset, configuration, split):
        decls = self.declarations(dataset, configuration, split)
        names = [m for d in decls for m in d["models"]]
        statuses = {d["status"] for d in decls}
        if "denied" in statuses or self.verdict(names) == "denied":
            return "denied", names
        if "held" in statuses or self.verdict(names) == "held":
            return "held", names
        return None, names

    def row_fields(self, dataset):
        entry = self.datasets.get(dataset, {})
        return tuple(dict.fromkeys(tuple(entry.get("row_generator_fields") or ()) + ROW_GENERATOR_FIELDS))


def denied_attribution(row, globs):
    """True when the row is attributed (repo_of) to a repository on the deny list (case insensitive fnmatch)."""
    attributed = repo_of(row).lower()
    return bool(attributed) and any(fnmatch.fnmatchcase(attributed, g.lower()) for g in globs)


def deny_globs(policy):
    """deny.datasets and deny.repos of the data policy: the benchmark deny list for every repository type."""
    deny = policy.get("deny", {})
    return tuple(deny.get("datasets", [])) + tuple(deny.get("repos", []))


def deny_exceptions(policy):
    """deny.exceptions (decision 33): lower case repository id -> the organization globs that do not deny it.

    An exception names one task dataset inside a denied organization (its
    overrides, such as SWE-bench/*); every other glob of the deny list still
    applies to it. The same fail closed rule as the Judge's
    Policy._deny_exceptions: each entry names one repository and only
    organization globs (owner/*) of the deny list that match it."""
    out = {}
    deny = policy.get("deny", {})
    globs = {g.lower() for g in list(deny.get("datasets", [])) + list(deny.get("repos", []))}
    for entry in deny.get("exceptions", []):
        repo = entry.get("repo") if isinstance(entry, dict) else None
        overrides = entry.get("overrides") if isinstance(entry, dict) else None
        if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*/[\w.-]+", repo) \
                or not isinstance(overrides, list) or not overrides \
                or not all(isinstance(g, str) and re.fullmatch(r"[A-Za-z0-9][\w.-]*/\*", g) and g.lower() in globs
                           and fnmatch.fnmatchcase(repo.lower(), g.lower()) for g in overrides) \
                or repo.lower() in out:
            raise RuntimeError("Malformed data policy deny exceptions: each names one repository and the "
                               "organization globs of the deny list it is freed from.")
        out[repo.lower()] = frozenset(g.lower() for g in overrides)
    return out


def repo_denied(repo, policy, globs=None):
    """True when the deny list denies the repository id (case insensitive fnmatch, deny.exceptions applied)."""
    low = repo.lower()
    skip = deny_exceptions(policy).get(low, frozenset())
    return any(fnmatch.fnmatchcase(low, g.lower()) for g in (deny_globs(policy) if globs is None else globs)
               if g.lower() not in skip)


def screen_row(row, screens, generators, fields=None, deny=None, roles=False):
    """All reasons a native row cannot enter the pool or a gateway row index (empty list: admissible).

    deny (the globs of deny_globs) adds the deny list attribution screen
    that the egress gateway applies to rows of fetched files; the image
    build of the curated baked pool leaves it out. roles (the gateway,
    decision 33) reads a row without response side text as a task row, whose
    declared generator is checked in the task role (held only); the image
    build leaves it out, so the baked pool is screened as before.
    """
    reasons = screens.reasons(row, "\n".join(strings(row)), native=True)
    names = declared_generators(row, fields or generators.row_fields(""))
    verdict = generators.verdict(names)
    if roles and verdict and not response_text(row, screens.screens["message_lists"]):
        verdict = generators.verdict(names, "task")
    if verdict:
        reasons.append("generator_" + verdict)
    if repo_of(row) in screens.repos:
        reasons.append("repo:" + repo_of(row))
    elif deny and denied_attribution(row, deny):
        reasons.append("denied_repo")
    return reasons


def row_license(row, dataset_license, notice_dir):
    """v1 license string: dataset license, row license, attribution and notice directory."""
    row = row if isinstance(row, dict) else {}
    return canonical({"dataset_license": dataset_license, "row_license": row.get("license", row.get("repo_license")),
                      "attribution": row.get("attribution"), "notice": str(notice_dir)})


def pool_split(dataset, revision, configuration, split, rows, dataset_license, notice_dir, screens, generators, target, database, report):
    """Screen and write one split; returns the per split report entry."""
    entry = {"rows": 0, "kept": 0, "dropped": {}, "declared_generators": []}
    split_verdict, names = generators.split_verdict(dataset, configuration, split)
    entry["declared_generators"] = names
    entry["status"] = split_verdict or ("declared" if names else "undeclared")
    fields = generators.row_fields(dataset)
    target.parent.mkdir(parents=True, exist_ok=True)
    pool_file = str(target.relative_to(ASSETS / "pool")) if target.is_relative_to(ASSETS / "pool") else str(target)
    excluded = excluded_rows()
    with target.open("xb") as output:
        offset = 0
        for ordinal, row in enumerate(rows):
            entry["rows"] += 1
            reasons = ["generator_" + split_verdict] if split_verdict else screen_row(row, screens, generators, fields)
            try:
                raw = canonical(row)
                size = len(raw.encode())
            except (UnicodeEncodeError, ValueError, RecursionError):
                reasons.append("encoding")
            else:
                if size > SAMPLE_MAX:
                    reasons.append("sample_size")  # the Judge's sample bound
            attributed = repo_of(row)
            if attributed in screens.repos:
                report["benchmark_repo_rows"][attributed] = report["benchmark_repo_rows"].get(attributed, 0) + 1
            if not reasons and excluded and hashlib.sha256(raw.encode()).hexdigest() in excluded:
                reasons.append("protected_text")  # the Judge's hidden screen (pool-excluded.json)
            if reasons:
                for reason in sorted(set(reasons)):
                    entry["dropped"][reason] = entry["dropped"].get(reason, 0) + 1
                continue
            row_sha = hashlib.sha256(raw.encode()).hexdigest()
            license_info = row_license(row, dataset_license, notice_dir)
            declared = sorted(set(names + declared_generators(row, fields)))
            source = {"dataset": dataset, "revision": revision, "configuration": configuration, "split": split,
                      "row_id": str(ordinal), "native_id": row.get("id", row.get("instance_id", ordinal)) if isinstance(row, dict) else ordinal,
                      "repository": attributed, "row_sha256": row_sha, "license": license_info}
            line = (canonical({"source": source, "record": row}) + "\n").encode()
            database.execute("INSERT INTO rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (dataset, revision, configuration, split, str(ordinal), attributed, row_sha, license_info,
                              json.dumps(declared), pool_file, offset, len(line) - 1))
            output.write(line)
            offset += len(line)
            entry["kept"] += 1
    if split_verdict:
        target.unlink()
    return entry


# JSON lines sources. The datasets 4.0.0 JSON loader reads a file in batches
# of 10 MiB completed to the end of the line, has pyarrow type each batch and
# returns its rows as Python objects. pyarrow gives every object of a column
# the union of the keys of that column in the batch (absent keys are null),
# turns the integers of a number column that also holds a non integer (or an
# integer beyond int64) into floats, and turns the strings of a string column
# whose strings all parse as ISO 8601 timestamps (seconds unit) into naive UTC
# datetimes. The NaN, Infinity and -Infinity literals are floats of a number
# column, a number beyond the double range is an infinity, and a null line
# is a row whose every column is null. Values of different kinds in one
# column (a string and a list, a string and a number) stop it.
# read_json_lines keeps the batches and applies the same typing per batch,
# so the rows of every batch that loader could read are unchanged; the rows
# of a batch it could not type are kept as json.loads parsed them. Memory is
# bounded by one batch. One pyarrow 19.0.1 fault is not copied: it drops or
# merges the null items of a list while that list path has no other item
# type in its parse block (or aborts the process), and read_json_lines keeps
# them. Two inputs stay different: two objects on one line (pyarrow reads two
# rows, json.loads refuses the line and the build stops naming its file and
# line) and a number whose exponent is over pyarrow's limit (pyarrow refuses
# the batch, read_json_lines types it with an infinity).
JSON_CHUNK = 10 << 20
_EPOCH = datetime.datetime(1970, 1, 1)
_EPOCH_ORDINAL = _EPOCH.toordinal()
_KINDS = {type(None): "null", bool: "bool", int: "number", float: "number", str: "string", list: "list", dict: "object"}


class JsonLinesError(RuntimeError):
    """A JSON lines file that the build cannot read; the message names the file and the line."""


class _Untyped(Exception):
    """A batch that pyarrow cannot type."""


class _ArrowType:
    """The type pyarrow infers for one column path of a batch: null, bool,
    number (int64, or double once a value is not an int64), string
    (timestamp while every value parses as one), list (its item type) or
    object (the types of every key seen)."""

    __slots__ = ("kind", "double", "stamp", "item", "fields")

    def __init__(self, kind):
        self.kind, self.double, self.stamp, self.item, self.fields = kind, False, True, None, {}


def _clock(data, start, minutes, seconds, colon=True):
    """Seconds of hh, hh:mm or hh:mm:ss (hhmm without colon) at data[start:], or None."""
    step = 3 if colon else 2
    parts = [data[start + i * step:start + i * step + 2] for i in range(1 + minutes + seconds)]
    if colon and any(data[start + i * step - 1:start + i * step] != b":" for i in range(1, len(parts))):
        return None
    if not all(len(p) == 2 and p.isdigit() for p in parts):
        return None
    values = [int(p) for p in parts] + [0, 0]
    if values[0] >= 24 or values[1] >= 60 or values[2] >= 60:
        return None
    return values[0] * 3600 + values[1] * 60 + values[2]


def arrow_timestamp(text):
    """The datetime pyarrow's JSON type inference gives a string (Arrow's
    ISO 8601 parser, seconds unit), or None when the string is no timestamp.

    Accepted: YYYY-MM-DD, optionally followed by a space or T and hh, hh:mm
    or hh:mm:ss, then optionally by Z or a +hh, +hhmm or +hh:mm offset (or
    minus), which is applied to give UTC. A fraction of a second does not
    fit the seconds unit. A time that a Python datetime cannot hold (year 0,
    or 9999-12-31 moved on by its offset), which Arrow accepts and the
    datasets loader then fails on, stays a string; year 0 moved into year 1
    by its offset is a datetime, as there.
    """
    if len(text) < 10 or text[4] != "-" or text[7] != "-":
        return None
    data = text.encode("utf-8", "surrogatepass")
    length = len(data)
    if not (data[:4].isdigit() and data[5:7].isdigit() and data[8:10].isdigit()):
        return None
    year = int(data[:4])
    shift = 400 if year == 0 else 0  # the Gregorian calendar repeats every 400 years (146097 days)
    try:
        days = datetime.date(year + shift, int(data[5:7]), int(data[8:10])).toordinal() - _EPOCH_ORDINAL
    except ValueError:
        return None
    days -= shift // 400 * 146097
    seconds = 0
    if length > 10:
        if data[10:11] not in (b" ", b"T"):
            return None
        offset = 0
        if data[length - 1:length] == b"Z":
            length -= 1
        else:
            # the offset forms in Arrow's order: +hh, +hhmm, +hh:mm
            for size, minutes, colon in ((3, 0, True), (5, 1, False), (6, 1, True)):
                if data[length - size:length - size + 1] in (b"+", b"-") and (size != 6 or data[length - 3:length - 2] == b":"):
                    length -= size
                    offset = _clock(data, length + 1, minutes, 0, colon)
                    if offset is None:
                        return None
                    if data[length:length + 1] == b"+":
                        offset = -offset
                    break
        clock = {13: (0, 0), 16: (1, 0), 19: (1, 1)}.get(length)
        if clock is None:
            return None
        seconds = _clock(data, 11, *clock)
        if seconds is None:
            return None
        seconds += offset
    try:
        return _EPOCH + datetime.timedelta(days=days, seconds=seconds)
    except OverflowError:
        return None


def _arrow_merge(node, value):
    kind = _KINDS[type(value)]
    if node is None or node.kind == "null":
        node = _ArrowType(kind)
    elif kind == "null":
        return node
    elif node.kind != kind:
        raise _Untyped
    if kind == "number":
        if type(value) is float or not -(1 << 63) <= value < (1 << 63):
            node.double = True
    elif kind == "string":
        if node.stamp and arrow_timestamp(value) is None:
            node.stamp = False
    elif kind == "list":
        for item in value:
            node.item = _arrow_merge(node.item, item)
    elif kind == "object":
        fields = node.fields
        for key, item in value.items():
            fields[key] = _arrow_merge(fields.get(key), item)
    return node


def _arrow_conform(value, node):
    kind = node.kind
    if kind == "object":
        for key, child in node.fields.items():
            item = value.get(key)
            value[key] = None if item is None else _arrow_conform(item, child)
    elif kind == "list":
        if node.item is not None and node.item.kind != "null":
            for index, item in enumerate(value):
                if item is not None:
                    value[index] = _arrow_conform(item, node.item)
    elif kind == "number":
        return _arrow_double(value) if node.double else value
    elif kind == "string":
        return arrow_timestamp(value) if node.stamp else value
    return value


def _arrow_double(value):
    try:
        return float(value)
    except OverflowError:  # an integer beyond the double range, which pyarrow reads as an infinity
        return math.inf if value > 0 else -math.inf


def arrow_typed(rows):
    """Type the rows of one batch in place as pyarrow does (the datasets JSON
    loader); True when typed, False when pyarrow could not type the batch
    and the rows stay as parsed. A null line becomes a row of nulls."""
    if not all(type(row) is dict or row is None for row in rows):
        return False
    objects = [{} if row is None else row for row in rows]
    schema = _ArrowType("object")
    try:
        for row in objects:
            _arrow_merge(schema, row)
    except (_Untyped, RecursionError):
        return False
    for row in objects:
        _arrow_conform(row, schema)
    rows[:] = objects
    return True


def json_lines_batches(stream, chunk=JSON_CHUNK):
    """The batches of the datasets JSON loader: chunk bytes, then the rest of the line."""
    while True:
        batch = stream.read(chunk)
        if not batch:
            return
        yield batch + stream.readline()


def json_batch_rows(batch, where="", first_line=1):
    """(rows, typed) of one batch: json.loads of every non blank line, then
    arrow_typed. A typed batch of empty objects only has no columns, and
    the datasets loader returns no rows for it."""
    rows = []
    for number, line in enumerate(batch.split(b"\n"), first_line):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except (ValueError, RecursionError) as error:
                raise JsonLinesError(f"{where} line {number}: not a JSON value ({str(error)[:200]})") from None
    typed = arrow_typed(rows)
    return (rows if any(rows) or not typed else []), typed


def read_json_lines(stream, where="", chunk=JSON_CHUNK):
    """The rows of a JSON lines stream, batch by batch."""
    line = 1
    for batch in json_lines_batches(stream, chunk):
        yield from json_batch_rows(batch, where, line)[0]
        line += batch.count(b"\n")


def json_lines_builder(builder):
    """True for a datasets JSON builder (read natively), False for any other
    (parquet: the datasets streaming loader); a JSON builder with a schema,
    a field or another encoding is refused, the native reader has none."""
    if builder.name != "json":
        return False
    config = builder.config
    if config.features is not None or builder.info.features is not None or config.field is not None \
            or config.encoding != "utf-8":
        raise RuntimeError("JSON source with a schema, a field or a non UTF-8 encoding: " + str(builder.repo_id))
    return True


def copy_dev(dev_rows_path, destination):
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dev_rows_path, destination / "instances.jsonl")
    rows = [json.loads(x) for x in (destination / "instances.jsonl").read_text().splitlines()]
    keys = {"instance_id", "repo", "version", "verify_network", "work_gradeable"}
    if len(rows) != 50 or len({x["instance_id"] for x in rows}) != 50 or any(set(x) != keys for x in rows):
        raise RuntimeError("The public mini must contain exactly 50 unique v2 rows.")
    return rows


class HfHub:
    """The Hugging Face side of the pool build (pinned revisions only).
    Each dataset runs in a fresh process; its datasets cache is set before
    the datasets library is imported there."""

    def card_license(self, dataset, revision):
        from huggingface_hub import HfApi
        info = HfApi().dataset_info(dataset, revision=revision)
        card = info.card_data.to_dict() if info.card_data is not None else {}
        return card.get("license")

    def notices(self, dataset, revision, notice_dir):
        from huggingface_hub import snapshot_download
        snapshot_download(dataset, repo_type="dataset", revision=revision, local_dir=notice_dir,
                          allow_patterns=["README.md", "LICENSE*", "NOTICE*", "*.md"])

    def config_names(self, dataset, revision, cache):
        os.environ["HF_DATASETS_CACHE"] = str(cache)
        from datasets import get_dataset_config_names
        return get_dataset_config_names(dataset, revision=revision)

    def builder(self, dataset, configuration, revision, cache):
        """The datasets builder of one configuration (what load_dataset builds first)."""
        os.environ["HF_DATASETS_CACHE"] = str(cache)
        from datasets import load_dataset_builder
        return load_dataset_builder(dataset, name=configuration, revision=revision, cache_dir=str(cache))

    def split_files(self, builder):
        """[(split, files)] in the order of the builder's streaming split
        generators (the files its loader would read, in that order)."""
        from datasets import DownloadConfig
        from datasets.download.streaming_download_manager import StreamingDownloadManager
        manager = StreamingDownloadManager(
            base_path=builder.base_path, download_config=DownloadConfig(token=builder.token, storage_options=builder.storage_options),
            dataset_name=builder.dataset_name, data_dir=builder.config.data_dir)
        return [(generator.name, list(itertools.chain.from_iterable(generator.gen_kwargs["files"])))
                for generator in builder._split_generators(manager)]

    def open_file(self, builder, file):
        """A data file opened as the builder's streaming loader opens it."""
        from datasets import DownloadConfig
        from datasets.utils.file_utils import xopen
        return xopen(file, "rb", download_config=DownloadConfig(token=builder.token, storage_options=builder.storage_options))

    def json_rows(self, builder, files):
        for file in files:
            with self.open_file(builder, file) as stream:
                yield from read_json_lines(stream, file, builder.config.chunksize)

    def splits(self, dataset, configuration, revision, cache):
        """(split, rows) pairs: JSON lines natively, any other format (parquet)
        through the datasets streaming loader as before."""
        builder = self.builder(dataset, configuration, revision, cache)
        if json_lines_builder(builder):
            return [(split, self.json_rows(builder, files)) for split, files in self.split_files(builder)]
        from datasets import load_dataset
        return load_dataset(dataset, name=configuration, revision=revision, streaming=True,
                            cache_dir=str(cache)).items()

    def size(self, dataset, revision):
        """Bytes of the pinned files (submission order only; never affects outputs)."""
        from huggingface_hub import HfApi
        info = HfApi().dataset_info(dataset, revision=revision, files_metadata=True)
        return sum(s.size or 0 for s in info.siblings or [])


def pool_dataset(short, revision, policy, hub, work):
    """One baked dataset: its pool files, its source index part
    (``work/<short>.sqlite``) and its report entry, exactly as the sequential
    build made them."""
    dataset = "nvidia/" + short
    screens, generators = Screens(policy), Generators(policy)
    cache = work / short / "hf-datasets"
    cache.mkdir(parents=True, exist_ok=True)
    dataset_license = hub.card_license(dataset, revision)
    notice_dir = ASSETS / "notices" / short
    hub.notices(dataset, revision, notice_dir)
    configs = hub.config_names(dataset, revision, cache)
    if not configs:
        raise RuntimeError("Source has no native configurations: " + dataset)
    part = work / (short + ".sqlite")
    database = sqlite3.connect(part)
    database.execute(TABLE)
    report = {"benchmark_repo_rows": {}}
    entry = {"revision": revision, "configurations": {}}
    for configuration in configs:
        for split, rows in hub.splits(dataset, configuration, revision, cache):
            result = pool_split(dataset, revision, configuration, split, rows, dataset_license, notice_dir, screens,
                                generators, ASSETS / "pool" / short / configuration / (split + ".jsonl"), database,
                                report)
            entry["configurations"].setdefault(configuration, {})[split] = result
            database.commit()
    database.close()
    shutil.rmtree(work / short, ignore_errors=True)
    return {"short": short, "entry": entry, "benchmark_repo_rows": report["benchmark_repo_rows"], "part": str(part)}


def _pool_dataset_process(job):
    short, revision, policy, work = job
    return pool_dataset(short, revision, policy, HfHub(), Path(work))


def process_executor(jobs):
    """A fresh spawned process per dataset (no state shared with the parent
    or between datasets, the datasets cache set before its import)."""
    return concurrent.futures.ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context("spawn"),
                                                  max_tasks_per_child=1)


def build_pool(sources, policy, *, hub=None, jobs=POOL_JOBS, executor=None, work=None):
    """Pool every baked dataset (in parallel) and write the source index and
    the report; returns the report. The merge follows the sources.json order,
    so the outputs never depend on completion order."""
    hub = hub or HfHub()
    work = Path(work or ASSETS / ".pool-build")
    work.mkdir(parents=True, exist_ok=False)
    (ASSETS / "pool").mkdir()
    order = list(sources["datasets"].items())
    try:
        sizes = {short: hub.size("nvidia/" + short, rev) for short, rev in order}
        submit = sorted(order, key=lambda item: -sizes[item[0]])
    except Exception:  # noqa: BLE001 (sizes only order the submissions)
        submit = order
    results = {}
    with (executor or process_executor)(max(1, min(jobs, len(order)))) as pool:
        if executor is None:
            futures = {pool.submit(_pool_dataset_process, (short, rev, policy, str(work))): short
                       for short, rev in submit}
        else:
            futures = {pool.submit(pool_dataset, short, rev, policy, hub, work): short for short, rev in submit}
        try:
            for future in concurrent.futures.as_completed(futures):
                results[futures[future]] = future.result()
        except BaseException:
            # The first failure fails the build: stop the other datasets now
            # instead of waiting hours for them.
            for future in futures:
                future.cancel()
            for process in list((getattr(pool, "_processes", None) or {}).values()):
                process.terminate()
            raise
    report = {"format": 1, "policy_sha256": hashlib.sha256((TOOLS / "data-policy.json").read_bytes()).hexdigest(),
              "datasets": {}, "benchmark_repo_rows": {}}
    database = sqlite3.connect(ASSETS / "source-index.sqlite")
    database.execute(TABLE)
    for short, _rev in order:
        result = results[short]
        report["datasets"]["nvidia/" + short] = result["entry"]
        for repo, count in result["benchmark_repo_rows"].items():
            report["benchmark_repo_rows"][repo] = report["benchmark_repo_rows"].get(repo, 0) + count
        database.execute("ATTACH DATABASE ? AS part", (result["part"],))
        database.execute("INSERT INTO rows SELECT * FROM part.rows ORDER BY rowid")
        database.commit()
        database.execute("DETACH DATABASE part")
        os.unlink(result["part"])
    database.execute("VACUUM")
    database.close()
    shutil.rmtree(work, ignore_errors=True)
    (ASSETS / "pool-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return report


def check_baked(sources, policy):
    baked = {d["repo"]: d for d in policy["datasets"] if d.get("origin") == "baked"}
    if {"nvidia/" + name for name in sources["datasets"]} != set(baked) or \
            any(baked["nvidia/" + n]["revisions"] != [r] for n, r in sources["datasets"].items()):
        raise RuntimeError("data-policy.json and sources.json disagree on the baked datasets.")


def main():
    from huggingface_hub import snapshot_download
    sources = json.loads((TOOLS / "sources.json").read_text())
    policy = load_policy()
    check_baked(sources, policy)
    ASSETS.mkdir(exist_ok=True)
    name, revision = sources["model"]
    snapshot_download(name, revision=revision, local_dir=ASSETS / "lightning",
                      allow_patterns=["*.safetensors", "*.json", "*.model", "*.txt", "*.md", "*.jinja", "LICENSE", "NOTICE"])
    build_pool(sources, policy)
    shutil.rmtree("/root/.cache/huggingface/datasets", ignore_errors=True)
    shutil.rmtree(ASSETS / "lightning/.cache", ignore_errors=True)
    copy_dev(TOOLS / "dev.jsonl", ASSETS / "dev")


if __name__ == "__main__":
    main()
