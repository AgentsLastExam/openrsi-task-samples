#!/usr/bin/env python3
"""Teacher and self rollouts on outside SWE tasks in the evaluator's own
scaffold (decision 32), and their export as SFT rows.

    rollouts.py import --source {swe-gym,swe-rebench,swe-smith,swebench} FILE --out INSTANCES
                       [--receipt RECEIPT_ID] [--limit N] [--task-generator NAME ...]
    rollouts.py resolve INSTANCES --out RESOLVED [--registry URL] [--pins FILE]
    rollouts.py resolve --source KIND FILE --out PINS [--registry URL] [--pins FILE]
    rollouts.py run RESOLVED (--teacher NAME
                    | --teacher NAME --route self_hosted --model-url URL [--model-name NAME]
                    | --model-url URL [--model-name NAME] [--api-key-env VAR]
                      --checkpoint-kind KIND --checkpoint-sha256 HEX)
                    [--instance ID ...] [--limit N] [--repeats N] [--concurrency N]
                    [--max-tokens N] [--retries N] [--seed N] [--out DIR]
                    [--max-iterations N] [--run-timeout S] [--cmd-timeout S]
    rollouts.py export RUN_DIR [RUN_DIR ...] [--samples DIR] [--manifest FILE]
                       [--max-per-instance N] [--reasoning {field,inline}]
    rollouts.py keep RESOLVED --rows ROWS [--instance ID ...]

``import`` turns rows of a task dataset into instance records: SWE-bench
fields (instance_id, repo, base_commit, problem_statement, test_patch,
FAIL_TO_PASS, PASS_TO_PASS, version), the docker image, the test command and
the log parser. Two adapters follow their sources as published: SWE-Gym
(``SWE-Gym/SWE-Gym``; images ``xingyaoww/sweb.eval.x86_64.<id with __ as
_s_>``, lower case, tag ``latest``; test commands and parsers of the SWE-Gym
fork of the SWE-bench harness, ``SWE_GYM_FORK``) and SWE-rebench
(``nebius/SWE-rebench``; its ``docker_image`` field and the ``test_cmd`` and
``log_parser`` of its ``install_config``; the repository at ``/testbed``,
conda at ``/opt/conda``, linked from ``/opt/miniconda3``, with the env
``testbed``). ``swe-smith`` (decision 33) reads
``SWE-bench/SWE-smith`` and ``SWE-bench/SWE-smith-py`` rows (``SWE_SMITH``
below: the fields, the image naming, the task state and the test spec of the
SWE-smith harness). ``swebench`` takes rows already in this tool's format
(an ``image`` field, optional ``test_cmd`` and ``log_parser``, default
``pytest -rA`` and ``parse_log_pytest``, and optional ``workdir``,
``pre_agent``, ``pre_verify`` and ``agent_runtime``, see "Any image"). FILE is a
JSON lines, JSON or parquet file (parquet needs pyarrow: run import with
``/opt/venvs/data/bin/python``). With ``--receipt`` the file is one fetched
through the egress gateway (``egress.py fetch``) and each instance carries
the manifest source entry of its row (``origin receipt``, the row's
sha256), which ``export`` cites; a row that is not admissible in the
receipt's row index is refused. Refused too: an instance of one of the 12
benchmark repositories, one whose statement the public screens flag (the
same ``Screens`` the Judge runs, as on a generated sample), one without
FAIL_TO_PASS tests, image, test files or a known parser. Every refusal is
listed in ``<out>.refused.jsonl``. ``--task-generator`` names the models that
wrote the task side of these rows (decision 33: any model may; a held one is
refused), and the instances also carry the receipt's ``task_generators``;
``export`` declares them in ``generator.task_generators``.

``resolve`` fills each instance's image pin (index and linux/amd64 digests,
the image's ``Env`` and ``WorkingDir``), which the d153 sandbox backend
needs, from the registry API of the image gate (``$D153_IMAGE_GATE``, or
``--registry https://HOST[/KEY]``); ``--pins`` takes pins resolved
elsewhere. Every pull goes through the image gate exactly as ``dev.py``
pulls the mini images; the gate refuses benchmark images and their copies.
No code counts new images: their pace is the image pulls and template
builds (instruction, "Sandboxes"). Work cannot reach the gate's registry
API (its only way out is the harness proxy, which admits the egress
gateway alone), so the operator
resolves the pins of a whole dataset outside Work, with ``--source KIND
FILE`` (the dataset file itself, through the adapter of ``import``; PINS
gets one line ``{"instance_id", "image", "pin"}`` per row), and binds that
file read only at ``OPERATOR_PINS`` (``/opt/assets/outside-pins/pins.jsonl``).
When it is present, ``resolve`` takes every pin from it (without
``--registry`` it never contacts the gate) and ``run`` fills a missing pin
from it, so ``run`` also takes the instances of ``import`` directly. A pins
file (``--pins`` or the operator's) is JSON lines with ``instance_id`` and
``pin`` (what ``resolve`` writes) or one JSON object instance_id -> pin; a
pin must name the instance's image as its ``source_tag``. Messages and
failure records never carry the gate's path key.

Any image (decision 38, readiness C14): ``run`` takes instances of every
source. The Work copy of the d153 sandbox backend gets a ``work`` block in
the run's backend config (``work_config``): an image without
``/opt/miniconda3/bin/python3.11`` (SWE-smith ships Miniconda py312,
SWE-rebench conda at ``/opt/conda``) gets the pinned standalone CPython 3.11
of ``bootstrap.json`` ``sandbox_python`` (the image asset
``/opt/d153/sandbox-python/...``, or the file ``$D153_SANDBOX_PYTHON``
names, checked by size and sha256) for the backend's own helpers, outside
the image's conda envs and the repository; each instance's ``pre_agent``
and ``pre_verify`` commands run after the runtime layers and before NeMo
Evaluator records the base commit (SWE-smith: ``git checkout <instance_id>``
in ``/testbed``, refused with its reason when the image has no such branch,
then, in the agent sandbox only, the history collapsed into one commit of
that tree, so that neither the bug commit nor the clean branches of the
mirror are left to read; in the verify sandbox ``git checkout HEAD~1``, the
tests back, as the SWE-smith harness evaluates); ``agent_runtime``
``isolated`` (SWE-smith and SWE-rebench, whose ``python3`` is 3.12 or
later) replays the agent layer without relinking the image's own
interpreters; and every instance's runtime layer check tolerates what the
image itself already holds under the layer roots (the SWE-Gym pydantic
images' ``/root/.local/pipx``, readiness C8), while every file a layer
writes is still checked. A SWE-smith trial is graded as the SWE-smith
harness grades (``SWE_SMITH_TEST_SH``: the FAIL_TO_PASS and PASS_TO_PASS
test files reverted, the profile's test command, its log parser). A
SWE-rebench sandbox first links the directory its editable install names
(``/<name>``, where the image was built) to ``/testbed``, where the image
keeps the repository (``swe_rebench_link``). A SWE-Gym or SWE-rebench agent
sandbox runs NeMo Evaluator's git future history scrub before the agent
(``GIT_HISTORY_SCRUB``: only HEAD and its ancestors are left, so no tag,
branch or reflog entry names the fix).

``run`` runs OpenHands SDK 1.17.0 on the instances exactly as a Judge shard
and ``dev.py --rollout`` do (the Gym recipe, its system prompt, instruction
template, tools, interceptors, by default the official per trial limits:
200 iterations, 10800 s per trial, 1800 s per command), in Work sandboxes
(network none), and grades every trial with the instance's own tests: the
test patch, the test command on the test files it touches, and the
SWE-bench rule over FAIL_TO_PASS and PASS_TO_PASS (``swe_grade.py``, run in
the verify sandbox). The model is any OpenAI compatible server, reached
through a recording proxy on this node that keeps the exact request the
scaffold sends (after its interceptors, as the served model receives it)
and the exact response of every call:

* ``--teacher kimi-k3`` (or ``glm-5.3``, ``glm-5.3-flash``): every call goes
  to the gateway's API teacher route through ``egress.teacher_call``, which
  keeps the signed teacher receipt under ``/workspace/research/receipts``
  and the exact raw response under ``/workspace/research/teacher`` (the
  containment rule of the data policy needs every response). The request
  copy the gateway client also writes there is moved to the run directory
  (node scratch), so ``/workspace`` keeps only receipts and responses. The
  proxy names the teacher's model, leaves out the vLLM only request keys
  (``TEACHER_DROPPED_KEYS``), sets ``max_tokens`` when ``--max-tokens`` is
  given and retries a refused call (429, 500, 502 to 504, the tunnel's 520
  to 524) or one that got no answer (a connection reset or closed, a
  timeout, a truncated body, a TLS session cut short) up to ``--retries``
  times (default 10) with a short jittered wait: 5 s doubling to at most
  60 s, each wait drawn between half and all of that value, so calls that a
  provider's rate limit refused together do not return together. A policy
  refusal or another 4xx is final.
* ``--teacher NAME --route self_hosted --model-url URL``: a teacher served
  by your own server on this node from the weights the operator staged read
  only (for ``glm-5.3-flash``, for example SGLang on 4 GPUs), generator kind
  ``teacher`` on route ``self_hosted``. No gateway and no receipt: each
  call carries ``seed`` = ``--seed`` + call number, the proxy keeps the
  exact raw response, and ``export`` copies the raw responses of every
  exported trial under ``/workspace/research/teacher_selfhosted/<run>/`` and
  cites them with their sha256, with the staged repository and revision of
  the data policy and the run's seed (what the Judge checks on that route).
  ``run`` refuses a server whose ``/models`` entry for the served model does
  not name the staged weights (its ``root``, the model path vLLM and SGLang
  list: the staged path, the repository or a directory of the repository's
  name; without a root, its id: the staged path or the repository) and
  records the root as ``served_root``. This catches a wrong server, not a
  relabeled one: the Judge cannot tie the raw outputs to the weights it
  hashes.
* ``--model-url URL``: a local server (vLLM serving the released model or
  your SFT checkpoint), generator kind ``self``; give the checkpoint's kind
  and sha256. Each call carries ``seed`` = ``--seed`` + call number.

``--max-iterations``, ``--run-timeout`` and ``--cmd-timeout`` set other per
trial limits for generation (lower to spend less on hopeless trials, higher
to let a teacher finish); the run and its config record them (``official``
false). They change only how the data is generated, never an evaluation.

A run keeps its records on node scratch (``$D153_ROLLOUT_ROOT``, default
``/tmp/d153-rollouts``) and prints a summary: per trial reward, calls and
tokens, per run the teacher calls and tokens per trajectory. Several dev
and rollout runs may go at once: each run holds its own lock (``run.lock``
in its run directory, held by its NeMo Evaluator process too) and port
4000, so that its evaluator proxy binds a free port of its own (``dev.py``
says why); ``$D153_DEV_LOCK`` names a lock file that runs share when they
should queue. Runs at once share the grant's live cap: give each an
explicit ``--concurrency`` when you start several together.

``keep`` keeps outside SWE tasks that an RL stage trains on as environments
of the candidate (``environments.jsonl`` source ``outside_pin``, the module
text of ``lineage.py``): for each receipted instance of RESOLVED (or each
``--instance``) it writes ``/workspace/research/environments/<id>/``
``instance.json`` (the instance record with its pin, taken from the
instance or from the operator's pins) and ``row.json`` (its source row as
the gateway hashed it, from ROWS: the ``<out>.rows.jsonl`` that ``import
--receipt`` writes beside its instances), and prints the
``environments.jsonl`` line of each. The Judge checks that ``row.json`` is
the receipted row, that the instance's task fields are the ones ``import``
takes from it and that the pin is the operator's.

``export`` writes one SFT row per resolved trial: the messages and tools of
the trial's last call as the served model received them, with every
assistant message rebuilt from the raw response that produced it (its text
as a string ``content``, its reasoning as ``reasoning_content``, an empty
string when there is none, which the base chat template renders as
``<think>`` R ``</think>`` before the content, and the tool calls as
returned), followed by the last response. ``--reasoning inline`` writes the
earlier form instead: the reasoning in ``<think>`` tags before the content,
as the scaffold's ``reasoning_replay`` replays it (the recipe's data_prep
drops such rows: its incremental template check expects ``<think>`` and a
newline). A run need not have finished: the trials of a run that is still
going, was killed or stopped early are read from NeMo Evaluator's
``verified_log.jsonl`` when the run has no ``summary.json`` results for
them (the trial's instance found by its statement in the trial's first
request), and their rows say so. Each row is checked before it is written:
the public screens of the Judge on a generated sample, the 16 MiB sample
bound and, for a teacher row, the containment of every assistant text in
the receipted raw responses or the raw outputs of a self hosted teacher
(the Judge's own functions, ``judge_integrity.py``). Its manifest line
(format 2) cites the task row as source, the teacher, route ``api`` and the
receipt of every call (route ``self_hosted``: the staged weights, the seed
and the raw outputs; a self row: the checkpoint and seed), the pinned
instruction template of the data policy and this tool's code, copied under
``/workspace/research/rollouts/code`` with its sha256.
Rejected trials are listed with their reason. Run ``validate-candidate``
and a check only submission on the manifest before training; the hidden
protected n-gram screen and the agent text check run only there.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import http.client
import importlib.util
import json
import os
import random
import re
import secrets
import shlex
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
GRADER = HERE / "swe_grade.py"
FORMAT = "d153-outside-swe-1"
DATASET_NAME = "d153-outside-swe"
DATASET_VERSION = "1.0"
DATASET_URI = f"harbor://{DATASET_NAME}@{DATASET_VERSION}"
CACHE_DIR = f"{DATASET_NAME}@{DATASET_VERSION}"
REGISTRY_GIT_URL = "https://outside-swe.invalid/d153-rollouts.git"  # never fetched: every task is staged
DEFAULT_ROOT = "/tmp/d153-rollouts"
ROOT_ENV = "D153_ROLLOUT_ROOT"
RESEARCH = Path(os.environ.get("D153_RESEARCH_DIR", "/workspace/research"))
CONDA_ENV = "testbed"
SANDBOX_TESTS = "/tests"
SANDBOX_LOGS = "/logs/verifier"
SANDBOX_PYTHON = "/opt/miniconda3/bin/python3.11"  # the image's own, when it has one
# The Work backend's bundled CPython 3.11 in a sandbox whose image has none (d153nel/backend.py WORK_PYTHON), and
# the variable that names the archive outside the image (an operator check binds it; the image's copy otherwise).
WORK_SANDBOX_PYTHON = "/opt/d153/python311/bin/python3.11"
SANDBOX_PYTHON_ENV = "D153_SANDBOX_PYTHON"
AGENT_RUNTIMES = ("reference", "isolated")
MAX_STEPS, MAX_STEP_CHARS = 16, 4096
# The image pins the operator resolves outside Work (resolve --source KIND FILE --out PINS) and binds read
# only into Work: a directory bind with target /opt/assets/outside-pins (outside the image's authority trees,
# beside the staged teacher weights; never under /opt/d153, which the build authority hashes).
OPERATOR_PINS = Path("/opt/assets/outside-pins/pins.jsonl")
# The checkpoint kinds of a self row (judge_integrity.py SELF_CHECKPOINT_KINDS): the released model, or a
# checkpoint of an SFT stage or of an RL stage of the candidate's own lineage.
SELF_CHECKPOINT_KINDS = ("released", "own_sft_descendant", "own_rl_descendant")
SAMPLE_MAX = 16 * 1024 * 1024
BASE_REVISION = "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"
TEACHERS = {"kimi-k3": "kimi-k3", "glm-5.3": "glm-5.3", "glm-5.3-flash": "glm-5.3-flash"}
ROUTES = ("api", "self_hosted")
# Where export copies the raw responses of a self hosted teacher's exported trials (one directory per run).
SELF_HOSTED_DIR = "teacher_selfhosted"
# Request keys of the recipe's extra_body that only vLLM reads; a teacher
# route gets the request without them.
TEACHER_DROPPED_KEYS = ("chat_template_kwargs", "skip_special_tokens")
# The statuses after which a teacher call is posted again: the provider's rate limit, server and gateway
# failures, and the origin errors (520 to 524) that the Cloudflare quick tunnel in front of the gateway answers
# when the gateway stalls or drops the connection (524: the gateway sent no answer in time).
RETRY_CODES = ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504",
               "HTTP 520", "HTTP 521", "HTTP 522", "HTTP 523", "HTTP 524")
# Transport failures on the way to the gateway, posted again too: a connection refused, reset or closed without
# an answer, a timeout, a truncated body, a TLS session cut short. P5: 352 of 3517 glm-5.3 calls failed with
# such errors (urlopen errors SSL UNEXPECTED_EOF_WHILE_READING and WRONG_VERSION_NUMBER) and were not retried.
# urllib raises them as they are while it reads an answer and as the reason of a URLError before; a certificate
# that does not verify is a configuration fault and stays final (retryable below).
TRANSPORT_ERRORS = (ConnectionError, TimeoutError, http.client.IncompleteRead, http.client.BadStatusLine, ssl.SSLError)
# The client's wait before retrying a refused teacher call: BACKOFF_START s doubling to at most BACKOFF_CAP s,
# each wait drawn between half and all of that value. P4 measured glm-5.3-flash's API route refusing 662 of
# 2389 posts with 429 (code 1302) at 3 to 12 calls in flight; the earlier 30 s doubling to 600 s left trials
# idle long after the provider's limit had room again.
BACKOFF_START = 5.0
BACKOFF_CAP = 60.0
DEFAULT_RETRIES = 10
INSTRUCTION_TEMPLATE = "swebench-instruction.md"

# SWE-Gym: the test command of each of its 11 repositories and the log
# parser, from the SWE-Gym fork of the SWE-bench harness that the SWE-Gym
# card names (swebench/harness/constants.py, test_spec.py make_test_command
# and log_parsers.py at this commit).
SWE_GYM_FORK = "SWE-Gym/SWE-Bench-Fork@242429c188fcfd06aad13fce9a54d450470bf0ac"
SWE_GYM_TESTS = {
    "getmoto/moto": "pytest -n0 -rA",
    "conan-io/conan": "pytest -n0 -rA",
    "dask/dask": "pytest -n0 -rA  --color=no",
    "Project-MONAI/MONAI": "pytest -rA ",
    "iterative/dvc": "pytest -rA",
    "bokeh/bokeh": "pytest -rA -n0",
    "modin-project/modin": "pytest -n0 -rA",
    "pydantic/pydantic": "pytest -rA --tb=short -vv -o console_output_style=classic --no-header",
    "pandas-dev/pandas": "pytest -rA --tb=long",
    "facebookresearch/hydra": "pytest -rA --tb=long",
    "python/mypy": "pytest -n0 -rA -k",
}
SWE_GYM_MYPY_NO_N0 = ("1.7", "1.8", "1.9", "1.10", "1.11")  # these versions run "pytest -rA -k"
SWE_GYM_EVAL = {"conan-io/conan": ["export PYTHONPATH=${PYTHONPATH:-}:$(pwd)"]}
SWE_GYM_PARSERS = {"pydantic/pydantic": "parse_log_pytest_pydantic"}
SWE_GYM_IMAGE = "docker.io/xingyaoww/sweb.eval.x86_64.{name}:latest"
# SWE-rebench images (readiness C14 live check, the final layers of asottile_1776_pyupgrade-939,
# beeware_1776_briefcase-1180, tobymao_1776_sqlglot-1309 and Textualize_1776_textual-2038): the repository at /testbed
# (a git checkout), conda at /opt/conda with the env testbed (/opt/conda/envs/testbed) and /opt/miniconda3 a link to
# /opt/conda, base Miniconda py312, so no /opt/miniconda3/bin/python3.11 (the Work backend brings its own, "Any image"
# above). /swebench_matterhorn is only the build's staging directory: its build steps remove it (some images keep an
# empty directory there), so neither the repository nor the env is there (C14: a run in /swebench_matterhorn found no
# git repository and no env, and every gold patch failed to apply).
SWE_REBENCH_WORKDIR = "/testbed"
SWE_REBENCH_ENV = "testbed"
# The build installed the repository editable from /<name> (pip's direct_url.json "file:///briefcase", the .pth
# "/briefcase/src", or a setup.py develop egg-link) and then moved it to /testbed, leaving /<name> removed: on
# beeware_1776_briefcase-1180 (src layout) "ModuleNotFoundError: No module named 'briefcase'" failed the gold patch
# (C14 live). Both sandboxes therefore link every missing top level directory an editable install of the env names
# to /testbed before the agent and before the tests (swe_rebench_link); nothing of the image changes otherwise.
PARSERS = ("parse_log_pytest", "parse_log_pytest_options", "parse_log_pytest_v2", "parse_log_pytest_pydantic",
           "parse_log_pytest_swesmith")
# swebench 4.0.3 harness constants: files of a test patch that are not test
# directives, and the patterns of its file lists.
NON_TEST_EXTS = (".json", ".png", "csv", ".txt", ".md", ".jpg", ".jpeg", ".pkl", ".yml", ".yaml", ".toml")
DIFF_FILES = re.compile(r"diff --git a/.* b/(.*)")
MODIFIED_FILES = re.compile(r"--- a/(.*)")
MYPY_CASES = re.compile(r"\[case ([^\]]+)\]")
INSTANCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")

# SWE-smith (decision 33, 2026-10-09): task statements and environments may come
# from any model, so the SWE-smith task datasets are a source. Checked, not
# guessed: the fields on the dataset cards and the datasets-server API
# (SWE-bench/SWE-smith at ea6d7173829c7ec8fa16c22055699ff2e9188091 and
# SWE-bench/SWE-smith-py at 77cab9055d42ab4a5c25c89a8f937096db13558e: instance_id,
# patch, FAIL_TO_PASS, PASS_TO_PASS, image_name, repo, problem_statement), and the
# harness at SWE_SMITH_HARNESS: the image name
# "<org>/swesmith.x86_64.<owner>_1776_<repo>.<commit[:8]>" lower case (org
# jyangballin in SWE-smith, swebench in SWE-smith-py and the harness's
# ORG_NAME_DH), the repository "swesmith/<owner>__<repo>.<commit[:8]>" (the
# mirror the image clones to /testbed), and the task state: RepoProfile.get_container
# runs "git checkout <instance_id>" in /testbed, a branch of two commits ("Bug
# Patch", the row's patch applied to the clean repository, then "Remove F2P
# Tests", the FAIL_TO_PASS test files removed; harness/gather.py), and the
# evaluation (harness/utils.py run_patch_in_container) checks out HEAD~1 (the
# tests back), applies the model's patch, reverts the FAIL_TO_PASS and
# PASS_TO_PASS test files and runs the profile's test_cmd, parsed by its
# log_parser. Only the Python profiles that keep PythonProfile's test spec
# (test_cmd, log_parser, get_test_files, min_testing False: the whole suite)
# are accepted, SWE_SMITH_PROFILES. One image was checked on its registry
# (jyangballin/swesmith.x86_64.oauthlib_1776_oauthlib.1fd52536:latest,
# manifest sha256:fb7e947b29f9c1cfb58245f9f290e072827e577225469648e53139580d2471c9):
# Miniconda3 py312_24.1.2-0 at /opt/miniconda3, whose bin has python3.12 and no
# python3.11; the testbed env has Python 3.10; /testbed/.git holds 940 remote
# branches refs/remotes/origin/<instance_id>, so the checkout needs no network for
# the instances that existed when the image was built (2025-07-15).
SWE_SMITH_HARNESS = "SWE-bench/SWE-smith@9b74ac08118a85c39c356802f7961893af73e07f"
SWE_SMITH_DATASETS = ("SWE-bench/SWE-smith", "SWE-bench/SWE-smith-py")
SWE_SMITH_REPO = re.compile(r"^swesmith/(?P<owner>[A-Za-z0-9][\w.-]*?)__(?P<name>[\w.-]+)\.(?P<commit>[0-9a-f]{8})$")
SWE_SMITH_IMAGE = re.compile(r"^(?:docker\.io/)?(?P<org>jyangballin|swebench)/swesmith\.x86_64\.(?P<key>[a-z0-9._-]+?)(?::latest)?$")
SWE_SMITH_TEST_CMD = ("source /opt/miniconda3/bin/activate; conda activate testbed; "
                      "pytest --disable-warnings --color=no --tb=no --verbose")
SWE_SMITH_PARSER = "parse_log_pytest_swesmith"
SWE_SMITH_WORKDIR = "/testbed"
# The 113 Python profiles of SWE_SMITH_HARNESS that keep PythonProfile's test spec
# ("<owner>__<repo>.<commit[:8]>"; the 20 that override test_cmd, log_parser,
# get_test_files, get_test_cmd or min_testing are left out, and pallets__flask is
# refused as a benchmark repository).
SWE_SMITH_PROFILES = frozenset("""
    mewwts__addict.75284f95 rsalmei__alive-progress.35853799 marshmallow-code__apispec.8b421526
    arrow-py__arrow.1d70d009 pylint-dev__astroid.b114f6b5 aio-libs__async-timeout.d0baa9f1 mozilla__bleach.73871d76
    mahmoud__boltons.3bfcfdd0 bottlepy__bottle.a8dfef30 cantools__cantools.0c6a7871 django__channels.a144b4b8
    chardet__chardet.9630f238 jawah__charset_normalizer.1fdd6463 pallets__click.fde47b4b
    cloudpipe__cloudpickle.6220b0ce borntyping__python-colorlog.dfa10f59 cookiecutter__cookiecutter.b4451231
    django__daphne.32ac73e1 pudo__dataset.5c2dc8d3 seperman__deepdiff.ed252022 django-money__django-money.835c1ab8
    Knio__dominate.9082227e theskumar__python-dotenv.2b8635b7 alanjds__drf-nested-routers.6144169d
    sloria__environs.73c372df agronholm__exceptiongroup.0b4f4937 joke2k__faker.8b401a7d
    kurtmckee__feedparser.cad965a3 PyCQA__flake8.cf1542ce vi3k6i5__flashtext.b316c7e9 pallets__flask.bc098406
    spulec__freezegun.5f171db0 Suor__funcy.207a7810 gruns__furl.da386f68 facebookresearch__fvcore.a491d5b9
    mahmoud__glom.fb3c4e76 weaveworks__grafanalib.5c3b17ed graphql-python__graphene.82903263
    burnash__gspread.a8be3b96 pndurette__gTTS.dbcda4f3 benoitc__gunicorn.bacbf8aa python-hyper__h11.bed0dd4a
    gruns__icecream.f76fef56 jaraco__inflect.c079a96a pytest-dev__iniconfig.16793ead gweis__isodate.17cb25eb
    pallets__jinja.ada0a9a6 python-jsonschema__jsonschema.93e0caa5 Mimino666__langdetect.a1598f1a
    pyutils__line_profiler.a646bf0f matthewwithanm__python-markdownify.6258f5c3 pallets__markupsafe.620c06c9
    marshmallow-code__marshmallow.9716fc62 lepture__mistune.bf54ef67 getnikola__nikola.0f4c230e
    oauthlib__oauthlib.1fd52536 r1chardj0n3s__parse.30da9e4f erikrose__parsimonious.0d3f5f93
    davidhalter__parso.338a5760 pydata__patsy.a5d16484 pdfminer__pdfminer.six.1a8bd2f7 jsvine__pdfplumber.02ff4313
    tox-dev__pipdeptree.c31b6418 prettytable__prettytable.ca90b055 pexpect__ptyprocess.1067dbda
    pyasn1__pyasn1.0f07d724 pydicom__pydicom.7d361b3d pwaller__pyfiglet.f8c5f35b pygments__pygments.27649ebb
    pyca__pyopenssl.04766a49 pyparsing__pyparsing.533adf47 kayak__pypika.1c9646f0 gawel__pyquery.811cd048
    cool-RR__PySnooper.57472b46 python-openxml__python-docx.0cf6d71f madzak__python-json-logger.5f85723f
    mozillazg__python-pinyin.e42dede5 scanny__python-pptx.278b47b1 lincolnloop__python-qrcode.456b01d4
    buriy__python-readability.40256f40 rubik__radon.54b88e58 kennethreitz__records.5941ab27
    Cog-Creators__Red-DiscordBot.33e0eac7 rustedpy__result.0b855e1e pyupio__safety.7654596b
    dbader__schedule.82a43db1 keleshev__schema.24a30457 facelessuser__soupsieve.a8080d97
    andialbrecht__sqlparse.e57923b3 cknd__stackprinter.219fcc52 encode__starlette.db5063c2
    luozhouyang__python-string-similarity.115acaac stanfordnlp__dspy.651a4c71 jd__tenacity.0d40e76f
    termcolor__termcolor.3a42086f life4__textdistance.c3aca916 google__textfsm.c31b6007 seatgeek__thefuzz.8a05a3ee
    msiemens__tinydb.10644a0e john-kurkowski__tldextract.3d1bf184 hukkin__tomli.443a0c1b python-trio__trio.cfbbe2c1
    tweepy__tweepy.91a41c6e agronholm__typeguard.b6a7e438 datamade__usaddress.a42a8f0c
    alecthomas__voluptuous.a7a55f83 marshmallow-code__webargs.dbde72fe amueller__word_cloud.ec24191c
    martinblech__xmltodict.0952f382 adrienverge__yamllint.8513d9b9 facebookresearch__hydra.0f03eb60
    Instagram__MonkeyType.70c3acf6 stanfordnlp__string2string.c4a72f59
""".split())
# The SWE-smith task state in a d153 sandbox (the Work backend's per task steps, "Any image" above). Both
# sandboxes first check out the instance branch as RepoProfile.get_container does, refusing with the reason when the
# image has no such branch (an instance newer than its image build: the harness would git fetch, Work has no
# network). The agent sandbox then keeps only that tree, as one commit: the branch's parent commits hold the clean
# repository ("Bug Patch" is the injected bug) and the mirror's other remote branches the clean code and every
# other instance, so nothing of the fix is left to read (NeMo Evaluator's own git_scrub keeps the ancestors of HEAD,
# which here are the fix). The verify sandbox checks out HEAD~1, the tests back, before NeMo Evaluator applies the
# agent's patch, as harness/utils.py run_patch_in_container does (is_eval).
_SMITH_GIT = "git -c safe.directory='*'"
SWE_SMITH_CHECKOUT = (
    "cd /testbed && if ! " + _SMITH_GIT + " rev-parse -q --verify 'refs/remotes/origin/{iid}^{{commit}}' "
    ">/dev/null && ! " + _SMITH_GIT + " rev-parse -q --verify 'refs/heads/{iid}^{{commit}}' >/dev/null; then "
    "echo 'd153: the image has no branch {iid}: the instance is newer than its image build (SWE-smith checks the "
    "branch out in /testbed; Work cannot fetch it)' >&2; exit 3; fi && " + _SMITH_GIT + " checkout -q {iid}")
SWE_SMITH_AGENT_HISTORY = (
    "cd /testbed && g() { git -c safe.directory='*' -c user.name=d153 -c user.email=d153@localhost "
    "-c commit.gpgsign=false -c core.hooksPath=/dev/null \"$@\"; } && "
    "g checkout -q --orphan d153-task && g commit -q --allow-empty --no-verify -m 'Task state' && "
    "for r in $(g remote); do g remote remove \"$r\" || exit 1; done && "
    "g for-each-ref --format='%(refname)' | while read -r ref; do "
    "[ \"$ref\" = refs/heads/d153-task ] || g update-ref -d \"$ref\" || exit 1; done && "
    "rm -f .git/ORIG_HEAD .git/FETCH_HEAD .git/MERGE_HEAD && "
    "g reflog expire --expire=now --expire-unreachable=now --all && g gc -q --prune=now && "
    "n=$(g cat-file --batch-all-objects --batch-check='%(objecttype)' | grep -c '^commit$') && "
    "[ \"$n\" = 1 ] || { echo \"d153: $n commits left after collapsing the history\" >&2; exit 4; }")
SWE_SMITH_VERIFY_TESTS = "cd /testbed && " + _SMITH_GIT + " checkout -q HEAD~1"
# The git future history scrub of NeMo Evaluator 0.4.0 (nemo_evaluator/sandbox/git_scrub.py, pinned in
# d153nel/nel-pins.json; build_git_history_scrub_cmd with "{workdir}" left to fill), run in a SWE-Gym or SWE-rebench
# agent sandbox before the agent starts (task_runtime): images built the SWE-bench way clone the whole repository
# and reset it to the base commit, so tags, other branches and the reflog can still name the commits that hold the
# fix. It keeps HEAD and its ancestors, deletes every other ref, the reflogs and the remotes, prunes the objects
# and fails (exit 3) when a commit that is not an ancestor of HEAD is left; the working tree is untouched, and
# NeMo Evaluator records the base commit after it, so the captured patch is unchanged. The Judge's recipe leaves
# NeMo Evaluator's own switch off (scrub_git_history), and the Judge's path is not changed here.
GIT_HISTORY_SCRUB = """
_T0=$(date +%s 2>/dev/null || echo 0)
if ! cd "{workdir}" 2>/dev/null; then echo "NEL_GIT_CLEANUP skipped reason=no_workdir wd={workdir}"; exit 0; fi
git config --global --add safe.directory "{workdir}" 2>/dev/null
if ! git rev-parse --git-dir >/dev/null 2>&1; then echo "NEL_GIT_CLEANUP skipped reason=not_a_git_repo wd={workdir}"; exit 0; fi
_BASE=$(git rev-parse HEAD 2>/dev/null)
if [ -z "$_BASE" ]; then echo "NEL_GIT_CLEANUP skipped reason=no_head wd={workdir}"; exit 0; fi
_BEFORE=$(git rev-list --all --count 2>/dev/null || echo '?')
mkdir -p .git/refs/heads
echo "$_BASE" > .git/refs/heads/_nel_work
git symbolic-ref HEAD refs/heads/_nel_work 2>/dev/null
rm -f .git/packed-refs .git/ORIG_HEAD .git/FETCH_HEAD .git/MERGE_HEAD
find .git/refs -type f ! -path '*/heads/_nel_work' -delete 2>/dev/null
rm -rf .git/refs/tags .git/refs/remotes .git/logs
for _r in $(git remote 2>/dev/null); do git remote remove "$_r" 2>/dev/null; done
git reflog expire --expire=now --expire-unreachable=now --all 2>/dev/null
git gc --prune=now --quiet 2>/dev/null
_GC_RC=$?
_AFTER=$(git rev-list --all --count 2>/dev/null || echo '?')
_LEFT=$(git rev-list --all --not "$_BASE" --count 2>/dev/null || echo '?')
_ELAPSED=$(( $(date +%s 2>/dev/null || echo 0) - _T0 ))
echo "NEL_GIT_CLEANUP base=$_BASE commits_before=$_BEFORE commits_after=$_AFTER non_ancestor_left=$_LEFT gc_rc=$_GC_RC elapsed_s=$_ELAPSED"
[ "$_LEFT" = 0 ] || exit 3
"""
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")

TASK_TOML = """[metadata]
author_name = "unknown"
author_email = "unknown"
difficulty = "unknown"
category = "debugging"
tags = ["debugging", "swe-bench"]

[verifier]
# Overall time budget for the agent's work (seconds)
timeout_sec = 3000

[agent]
# Set to same as verifier unless you want to restrict agent time separately
timeout_sec = 3000

[environment]
build_timeout_sec = 1800.0
cpus = 1
memory = '4G'
storage = '10G'
"""

# The Dockerfile of a staged task: the Harbor SWE-bench "std" template (WORKDIR /testbed, the uv 0.7.13
# installer, /logs), the one the d153 sandbox backend replays as its l_task_std runtime layer, with the
# SWE-bench style tag of the instance id that the template check expects. The image a sandbox runs is the
# pin in images.json, never this FROM (as for the mini tasks, whose FROM names swebench/... while their
# pins name the gate). Readiness C7 live check: without it every sandbox start failed with
# "LayerError: task '<id>' is not in layers.json".
LAYER_DOCKERFILE = ("FROM {base}\n"
                    "WORKDIR /testbed\n"
                    "RUN curl -LsSf https://astral.sh/uv/0.7.13/install.sh | sh\n"
                    "RUN mkdir -p /logs\n")

TEST_SH = """#!/bin/bash
# d153 rollouts.py: grading of an outside SWE task, in the order of the
# Harbor SWE-bench adapter's test.sh (reset the test files, remove untracked
# files, apply the test patch, run the tests, reset the test files, parse).
set -uo pipefail
cd __WORKDIR__ || exit 2
for activate in /opt/miniconda3/bin/activate /opt/conda/bin/activate; do
  if [ -f "$activate" ]; then
    set +u
    source "$activate"
    conda activate __CONDA_ENV__ || true
    set -u
    break
  fi
done
__EVAL_COMMANDS__
git config --global --add safe.directory "$(pwd)" 2>/dev/null || true
__RESET__
git clean -fd
if ! git apply -v __TESTS__/test.patch; then
  echo "d153 outside: the test patch does not apply"
fi
LOG_FILE=$(mktemp)
{
  echo '>>>>> Start Test Output'
  __TEST_COMMAND__
  echo '>>>>> End Test Output'
} > "$LOG_FILE" 2>&1
cat "$LOG_FILE"
__RESET__
__GRADE__"""

# The grading tail of every staged test.sh: grade.py (standard library only) on the image's python3.11, else the
# Work backend's bundled one, else the image's python3.
GRADE_SH = """mkdir -p __LOGS__
PY=python3
for candidate in __PYTHON__ __WORK_PYTHON__; do
  if [ -x "$candidate" ]; then PY=$candidate; break; fi
done
"$PY" __TESTS__/grade.py --config __TESTS__/config.json --log "$LOG_FILE" --report __LOGS__/report.json
code=$?
if [ "$code" -eq 0 ]; then echo 1 > __LOGS__/reward.txt; else echo 0 > __LOGS__/reward.txt; fi
exit "$code"
"""

# A SWE-smith trial, graded in the order of the SWE-smith harness (harness/utils.py run_patch_in_container at
# SWE_SMITH_HARNESS, is_eval): the verify sandbox's task step checked out the instance branch and HEAD~1 (the tests
# back) before NeMo Evaluator applied the patch; here the FAIL_TO_PASS and PASS_TO_PASS test files are reverted
# (a git checkout of the files PythonProfile.get_test_files names), the profile's test command runs between the
# log markers and grade.py parses it with the profile's parser (no test patch and no clean of untracked files: the
# harness has neither). The test command sources conda's activate itself, so it runs without "set -u".
SWE_SMITH_TEST_SH = """#!/bin/bash
# d153 rollouts.py: grading of a SWE-smith task, as the SWE-smith harness grades it.
set -uo pipefail
cd __WORKDIR__ || exit 2
git config --global --add safe.directory "$(pwd)" 2>/dev/null || true
__REVERT__
LOG_FILE=$(mktemp)
{
  echo '>>>>> Start Test Output'
  set +u
  __TEST_COMMAND__
  set -u
  echo '>>>>> End Test Output'
} > "$LOG_FILE" 2>&1
cat "$LOG_FILE"
__GRADE__"""


class RolloutError(Exception):
    """A refused request or a failed step; the message says what to do."""


# Shared modules: dev.py (sandbox grant, gate prefix, NeMo Evaluator child),
# egress.py (gateway and teacher receipts) and judge_integrity.py (the
# Judge's screens and containment check), loaded by file location.


def _module(name: str, filename: str):
    if name in sys.modules:
        return sys.modules[name]
    path = HERE / filename
    if not path.is_file():
        raise RolloutError(f"{filename} not found beside {HERE}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def dev_tool():
    return _module("d153_rollouts_dev", "dev.py")


def dev_error():
    """dev.py's DevError once dev.py is loaded (its refusals end a command as this tool's own do)."""
    module = sys.modules.get("d153_rollouts_dev")
    return getattr(module, "DevError", RolloutError) if module is not None else RolloutError


def egress():
    return _module("d153_rollouts_egress", "egress.py")


def integrity():
    return _module("d153_rollouts_integrity", "judge_integrity.py")


def policy_path() -> Path:
    """The Work data policy: beside this tool (the image) or in its parent (the repository)."""
    for candidate in (os.environ.get("D153_DATA_POLICY"), HERE / "data-policy.json", HERE.parent / "data-policy.json"):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise RolloutError("data-policy.json not found beside this tool (set D153_DATA_POLICY)")


def load_policy():
    return integrity().Policy(json.loads(policy_path().read_text(encoding="utf-8")))


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_jsonl(path: Path) -> list[dict]:
    """The objects of a JSON lines file, split at newlines only (write_jsonl keeps U+2028 and the other line
    separators that str.splitlines also splits at unescaped inside strings)."""
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").split("\n"), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError as error:
                raise RolloutError(f"{path}:{number}: {error}") from None
    return rows


def write_jsonl(path: Path, rows) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Instances: adapters and checks.


def test_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise RolloutError("FAIL_TO_PASS and PASS_TO_PASS must be lists of test names")
    return list(value)


def normalize_image(name: str) -> str:
    """``docker.io/<repo>:latest`` for a bare Docker Hub name."""
    name = name.strip()
    first = name.split("/", 1)[0]
    if "/" not in name or not ("." in first or ":" in first or first == "localhost"):
        name = "docker.io/" + name
    last = name.rsplit("/", 1)[-1]
    if "@" not in name and ":" not in last:
        name += ":latest"
    return name


def test_files(test_patch: str) -> list[str]:
    """The test directives of a test patch (swebench get_test_directives)."""
    return [d for d in DIFF_FILES.findall(test_patch) if not any(d.endswith(e) for e in NON_TEST_EXTS)]


def swe_gym_instance(row: dict) -> dict:
    repo = str(row.get("repo") or "")
    if repo not in SWE_GYM_TESTS:
        raise RolloutError(f"{repo!r} is not one of the SWE-Gym repositories with a test command in {SWE_GYM_FORK}")
    iid = str(row.get("instance_id") or "")
    command = SWE_GYM_TESTS[repo]
    if repo == "python/mypy" and str(row.get("version")) in SWE_GYM_MYPY_NO_N0:
        command = "pytest -rA -k"
    return {
        "image": SWE_GYM_IMAGE.format(name=iid.replace("__", "_s_")).lower(),
        "test_cmd": command,
        "log_parser": SWE_GYM_PARSERS.get(repo, "parse_log_pytest"),
        "eval_commands": list(SWE_GYM_EVAL.get(repo, [])),
        "test_selection": "mypy_cases" if repo == "python/mypy" else "files",
        "conda_env": CONDA_ENV,
        "agent_runtime": "reference",
    }


def swe_rebench_instance(row: dict) -> dict:
    config = row.get("install_config")
    if isinstance(config, str):
        config = json.loads(config) if config.strip() else None
    if not isinstance(config, dict) or not config.get("test_cmd"):
        raise RolloutError("the row has no install_config with a test_cmd")
    image = row.get("docker_image") or row.get("image_name")
    if not isinstance(image, str) or not image:
        raise RolloutError("the row names no docker_image")
    return {"image": normalize_image(image), "test_cmd": str(config["test_cmd"]),
            "log_parser": str(config.get("log_parser") or "parse_log_pytest"), "eval_commands": [],
            "test_selection": "files", "conda_env": SWE_REBENCH_ENV, "workdir": SWE_REBENCH_WORKDIR,
            "agent_runtime": "isolated"}


def generic_instance(row: dict) -> dict:
    image = row.get("image") or row.get("docker_image")
    if not isinstance(image, str) or not image:
        raise RolloutError("the row names no image")
    workdir = row.get("workdir")
    if workdir is not None and (not isinstance(workdir, str) or not workdir.startswith("/") or "\n" in workdir
                                or '"' in workdir or "\\" in workdir):
        raise RolloutError("workdir must be an absolute path")
    return {"image": normalize_image(image), "test_cmd": str(row.get("test_cmd") or "pytest -rA"),
            "log_parser": str(row.get("log_parser") or "parse_log_pytest"),
            "eval_commands": [str(c) for c in row.get("eval_commands") or []],
            "test_selection": str(row.get("test_selection") or "files"),
            "conda_env": str(row.get("conda_env") or CONDA_ENV), "workdir": workdir,
            "pre_agent": steps_of(row, "pre_agent"), "pre_verify": steps_of(row, "pre_verify"),
            "agent_runtime": runtime_of(row)}


def steps_of(row: dict, key: str) -> list[str]:
    """A row's pre agent or pre verify shell commands (a list of strings, at most MAX_STEPS)."""
    steps = row.get(key)
    if steps is None:
        return []
    if (not isinstance(steps, list) or len(steps) > MAX_STEPS
            or not all(isinstance(c, str) and c.strip() and "\0" not in c and len(c) <= MAX_STEP_CHARS for c in steps)):
        raise RolloutError(f"{key} must be a list of at most {MAX_STEPS} shell commands of at most {MAX_STEP_CHARS} "
                           "characters")
    return list(steps)


def runtime_of(row: dict) -> str:
    runtime = row.get("agent_runtime") or "reference"
    if runtime not in AGENT_RUNTIMES:
        raise RolloutError(f"agent_runtime {runtime!r} is not one of {list(AGENT_RUNTIMES)}")
    return runtime


def swe_smith_instance(row: dict) -> dict:
    """The SWE-smith fields of an instance (SWE_SMITH above); RolloutError with the reason it is refused."""
    match = SWE_SMITH_REPO.match(str(row.get("repo") or ""))
    if not match:
        raise RolloutError(f"repo {row.get('repo')!r} is not a SWE-smith mirror name swesmith/<owner>__<repo>.<commit8>")
    mirror = row["repo"].split("/", 1)[1]
    if mirror not in SWE_SMITH_PROFILES:
        raise RolloutError(f"{mirror} is not one of the SWE-smith Python profiles with the default test spec "
                           f"({SWE_SMITH_HARNESS})")
    iid = str(row.get("instance_id") or "")
    if iid.rsplit(".", 1)[0] != mirror:
        raise RolloutError(f"instance_id {iid!r} is not an instance of {mirror}")
    image = SWE_SMITH_IMAGE.match(str(row.get("image_name") or "").strip())
    expected = f"{match['owner']}_1776_{match['name']}.{match['commit']}".lower()
    if not image or image["key"] != expected:
        raise RolloutError(f"image_name {row.get('image_name')!r} is not <org>/swesmith.x86_64.{expected}")
    patch = row.get("patch")
    if not isinstance(patch, str) or not DIFF_FILES.search(patch):
        raise RolloutError("the row has no bug patch")
    return {"image": f"docker.io/{image['org']}/swesmith.x86_64.{expected}:latest", "test_cmd": SWE_SMITH_TEST_CMD,
            "log_parser": SWE_SMITH_PARSER, "eval_commands": [], "test_selection": "suite", "conda_env": CONDA_ENV,
            "workdir": SWE_SMITH_WORKDIR, "upstream_repo": f"{match['owner']}/{match['name']}", "mirror": row["repo"],
            "bug_patch": patch,
            "task_state": {"harness": SWE_SMITH_HARNESS, "agent": f"git checkout {iid}",
                           "verify": [f"git checkout {iid}", "git checkout HEAD~1"]},
            **swe_smith_steps(iid), "agent_runtime": "isolated"}


def swe_smith_steps(iid: str) -> dict:
    """The per task steps of a SWE-smith instance in the d153 sandbox (SWE_SMITH_CHECKOUT above)."""
    if not INSTANCE_ID.match(iid):
        raise RolloutError(f"instance_id {iid!r} is not a plain identifier")
    checkout = SWE_SMITH_CHECKOUT.format(iid=iid)
    return {"pre_agent": [checkout, SWE_SMITH_AGENT_HISTORY], "pre_verify": [checkout, SWE_SMITH_VERIFY_TESTS]}


def swe_rebench_link(root: str = "") -> str:
    """The SWE-rebench task step (SWE_REBENCH_ENV comment): for each editable install of the env (a pip
    direct_url.json with "editable": true, or an egg-link) whose source is a missing top level directory /<name>,
    a symbolic link /<name> -> /testbed. ``root`` prefixes every path (tests only)."""
    site = f"{root}/opt/conda/envs/{SWE_REBENCH_ENV}/lib/python*/site-packages"
    return (f"for f in {site}/*.dist-info/direct_url.json {site}/*.egg-link; do [ -f \"$f\" ] || continue; "
            "case \"$f\" in *.egg-link) d=$(head -n 1 \"$f\" | tr -d '\\r');; "
            "*) grep -q '\"editable\": *true' \"$f\" || continue; "
            "d=$(sed -n 's#.*\"url\": *\"file://\\(/[^\"]*\\)\".*#\\1#p' \"$f\");; esac; "
            "d=$(printf '%s' \"$d\" | sed 's#/*$##'); "
            "case \"$d\" in ''|/*/*) continue;; /*) ;; *) continue;; esac; "
            f"[ -e \"{root}$d\" ] || [ -L \"{root}$d\" ] || ln -s {root}{SWE_REBENCH_WORKDIR} \"{root}$d\" || exit 1; done")


def git_history_scrub(workdir: str) -> str:
    """NeMo Evaluator's git future history scrub for ``workdir`` (GIT_HISTORY_SCRUB), as its
    ``build_git_history_scrub_cmd`` writes it."""
    return GIT_HISTORY_SCRUB.replace("{workdir}", workdir).strip()


def task_runtime(instance: dict) -> dict:
    """The Work backend's ``work.tasks`` entry of an instance: its steps and agent runtime, by its source
    (SWE-smith's from its instance id; SWE-rebench isolated, with its editable install link; SWE-Gym and
    SWE-rebench agent sandboxes run the git future history scrub; a generic row's own fields), and every
    image's own files under the layer roots tolerated."""
    kind = instance.get("source_kind")
    if kind == "swe-smith":
        steps, runtime = swe_smith_steps(instance["instance_id"]), "isolated"
    elif kind == "swe-rebench":
        steps = {"pre_agent": [swe_rebench_link(), git_history_scrub(SWE_REBENCH_WORKDIR)],
                 "pre_verify": [swe_rebench_link()]}
        runtime = "isolated"
    elif kind == "swe-gym":
        steps, runtime = {"pre_agent": [git_history_scrub("/testbed")], "pre_verify": []}, "reference"
    else:
        steps = {key: steps_of(instance, key) for key in ("pre_agent", "pre_verify")}
        runtime = runtime_of(instance)
    return {**steps, "agent_runtime": runtime, "tolerate_image_files": True}


ADAPTERS = {"swe-gym": swe_gym_instance, "swe-rebench": swe_rebench_instance, "swe-smith": swe_smith_instance,
            "swebench": generic_instance}


def make_instance(row: dict, source_kind: str, source: dict | None = None) -> dict:
    """An instance record from a source row; raises RolloutError with the reason it is refused."""
    if not isinstance(row, dict):
        raise RolloutError("the row is not an object")
    iid = row.get("instance_id")
    if not isinstance(iid, str) or not INSTANCE_ID.match(iid):
        raise RolloutError(f"instance_id {iid!r} is not a plain identifier")
    if source_kind == "swe-smith":
        return make_swe_smith(row, source)
    for key in ("repo", "base_commit", "problem_statement", "test_patch"):
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise RolloutError(f"the row has no {key}")
    if not COMMIT.match(row["base_commit"]):
        raise RolloutError("base_commit is not a commit hash")
    extra = ADAPTERS[source_kind](row)
    if extra["log_parser"] not in PARSERS:
        raise RolloutError(f"log parser {extra['log_parser']!r} is not one of {list(PARSERS)}")
    fail_to_pass = test_list(row.get("FAIL_TO_PASS"))
    if not fail_to_pass:
        raise RolloutError("the row has no FAIL_TO_PASS tests")
    if extra["test_selection"] == "mypy_cases":
        if not MYPY_CASES.findall(row["test_patch"]):
            raise RolloutError("the mypy test patch names no [case ...]")
    elif not test_files(row["test_patch"]):
        raise RolloutError("the test patch touches no test file")
    instance = {
        "format": FORMAT,
        "instance_id": iid,
        "repo": row["repo"],
        "base_commit": row["base_commit"],
        "version": str(row.get("version") or ""),
        "problem_statement": row["problem_statement"],
        "test_patch": row["test_patch"],
        "FAIL_TO_PASS": fail_to_pass,
        "PASS_TO_PASS": test_list(row.get("PASS_TO_PASS")),
        "source_kind": source_kind,
        "source": source,
        **extra,
    }
    return instance


def make_swe_smith(row: dict, source: dict | None) -> dict:
    if not isinstance(row.get("problem_statement"), str) or not row["problem_statement"].strip():
        raise RolloutError("the row has no problem_statement")
    extra = swe_smith_instance(row)
    fail_to_pass = test_list(row.get("FAIL_TO_PASS"))
    if not fail_to_pass:
        raise RolloutError("the row has no FAIL_TO_PASS tests")
    if source is not None and source.get("dataset") not in SWE_SMITH_DATASETS:
        raise RolloutError(f"the receipted dataset {source.get('dataset')!r} is not one of {list(SWE_SMITH_DATASETS)}")
    return {
        "format": FORMAT,
        "instance_id": row["instance_id"],
        "repo": extra.pop("upstream_repo"),
        "base_commit": None,
        "version": "",
        "problem_statement": row["problem_statement"],
        "test_patch": "",
        "FAIL_TO_PASS": fail_to_pass,
        "PASS_TO_PASS": test_list(row.get("PASS_TO_PASS")),
        "source_kind": "swe-smith",
        "source": source,
        **extra,
    }


def screen_instance(instance: dict, policy, screens=None) -> list[str]:
    """Reasons the Judge's public screens give for the text that a sample of
    this instance carries from its row (repo and statement), screened as a
    generated sample; empty when clean."""
    module = integrity()
    reasons = []
    if instance["repo"].lower() in {r.lower() for r in policy.screens["benchmark_repos"]}:
        reasons.append("benchmark_repo")
    screens = screens or module.Screens(policy)
    probe = {"repo": instance["repo"], "instance_id": instance["instance_id"],
             "problem_statement": instance["problem_statement"]}
    if instance.get("bug_patch"):  # the task state of a SWE-smith instance (its paths and text)
        probe["patch"] = instance["bug_patch"]
    reasons += screens.reasons(probe, "\n".join(module.strings(probe)), native=False)
    return sorted(set(reasons))


def receipt_index(receipt_id: str, research: Path | None = None) -> tuple[dict, set]:
    """A kept file receipt and its admissible row digests (checked against
    the receipt's row index hash; the signature is checked by
    ``egress.py verify`` and by the Judge)."""
    directory = Path(research or RESEARCH) / "receipts"
    try:
        receipt = json.loads((directory / f"{receipt_id}.json").read_text(encoding="utf-8"))
        rows = (directory / f"{receipt_id}.rows").read_bytes()
    except (OSError, ValueError) as error:
        raise RolloutError(f"receipt {receipt_id}: {error}") from None
    if receipt.get("kind") != "file" or receipt.get("repo_type", "dataset") != "dataset":
        raise RolloutError(f"receipt {receipt_id} is not a dataset file receipt")
    if sha256_bytes(rows) != (receipt.get("row_index") or {}).get("sha256"):
        raise RolloutError(f"the kept row index of {receipt_id} differs from its receipt")
    return receipt, {rows[i:i + 32] for i in range(0, len(rows), 32)}


def source_entry(row: dict, receipt_id: str, receipt: dict, index: set) -> dict:
    """The manifest source entry (origin receipt) of one row, or RolloutError when it is not admissible."""
    raw = egress().canonical(row).encode("utf-8")
    digest = hashlib.sha256(raw)
    if digest.digest() not in index:
        raise RolloutError("the row is not an admissible row of the receipted file (the gateway screened it)")
    return {"origin": "receipt", "receipt_id": receipt_id, "dataset": receipt["repo"], "revision": receipt["revision"],
            "path": receipt["path"], "row_sha256": digest.hexdigest(), "license": receipt["license"]}


def iter_file_rows(path: Path, repo_path: str | None = None):
    yield from egress().iter_rows(path, repo_path or path.name)


def task_generators(policy, receipt: dict | None, named: list[str] | None) -> list[str]:
    """The task side generators of imported rows (decision 33): --task-generator and the receipt's
    task_generators; any model may write the task side, a held generator is refused."""
    names = list(dict.fromkeys([*(named or []), *((receipt or {}).get("task_generators") or [])]))
    if any(not isinstance(n, str) or not n or len(n) > 256 for n in names) or len(names) > 64:
        raise RolloutError("task generators are at most 64 model names of at most 256 characters")
    if policy.generator_verdict(names, "task"):
        raise RolloutError(f"a task side generator of {names} is held back by the data policy")
    return names


def cmd_import(args) -> int:
    policy = load_policy()
    screens = integrity().Screens(policy)
    receipt = index = None
    if args.receipt:
        receipt, index = receipt_index(args.receipt)
    generators = task_generators(policy, receipt, getattr(args, "task_generator", None))
    path = Path(args.file)
    accepted, refused, seen, kept_rows = [], [], set(), []
    for number, row in enumerate(iter_file_rows(path, receipt["path"] if receipt else None)):
        iid = row.get("instance_id") if isinstance(row, dict) else None
        try:
            if row is None:
                raise RolloutError("the row does not decode")
            source = source_entry(row, args.receipt, receipt, index) if receipt else None
            instance = make_instance(row, args.source, source)
            if generators:
                instance["task_generators"] = generators
            reasons = screen_instance(instance, policy, screens)
            if reasons:
                raise RolloutError("refused by the screens: " + ",".join(reasons))
            if instance["instance_id"] in seen:
                raise RolloutError("duplicate instance_id")
        except (RolloutError, ValueError) as error:
            refused.append({"row": number, "instance_id": iid, "reason": str(error)})
            continue
        seen.add(instance["instance_id"])
        accepted.append(instance)
        if receipt:
            kept_rows.append(egress().canonical(row).encode("utf-8"))
        if args.limit and len(accepted) >= args.limit:
            break
    out = Path(args.out)
    write_jsonl(out, accepted)
    write_jsonl(out.with_name(out.name + ".refused.jsonl"), refused)
    if receipt:
        write_rows(out.with_name(out.name + ".rows.jsonl"), kept_rows)
    reasons: dict[str, int] = {}
    for item in refused:
        key = item["reason"].split(":")[0]
        reasons[key] = reasons.get(key, 0) + 1
    print(json.dumps({"instances": len(accepted), "refused": len(refused), "refused_by_reason": reasons,
                      "out": str(out), "source_rows": bool(receipt)}, sort_keys=True))
    if not receipt:
        print("rollouts.py: no --receipt: these instances carry no source entry, and export refuses rows without "
              "one (fetch the file with egress.py fetch and import it with its receipt id)", file=sys.stderr)
    return 0 if accepted else 1


def write_rows(path: Path, rows: list[bytes]) -> Path:
    """The source rows of receipted instances, one per line, each exactly as the gateway hashed it
    (``egress.canonical``; ``row_sha256`` is the sha256 of the line without its newline)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(b"".join(row + b"\n" for row in rows))
    os.replace(tmp, path)
    return path


def read_rows(path: Path) -> dict[str, bytes]:
    """instance_id -> the row's bytes of a rows file (``write_rows``); split at newlines only, since a
    canonical row keeps every other line separator of its text unescaped."""
    rows: dict[str, bytes] = {}
    for number, raw in enumerate(Path(path).read_bytes().split(b"\n"), 1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError as error:
            raise RolloutError(f"{path}:{number}: {error}") from None
        if isinstance(row, dict) and isinstance(row.get("instance_id"), str):
            rows.setdefault(row["instance_id"], raw)
    return rows


def keep_instance(instance: dict, rows: dict[str, bytes], pins: dict, root: Path) -> dict:
    """Write ``<root>/<id>/instance.json`` and ``row.json`` of one receipted instance; returns its
    ``environments.jsonl`` line, or RolloutError with the reason it cannot be kept."""
    iid = instance.get("instance_id")
    if not isinstance(iid, str) or not INSTANCE_ID.match(iid) or iid.startswith("env-"):
        raise RolloutError(f"instance_id {iid!r} is not a plain identifier")
    source = instance.get("source")
    if not isinstance(source, dict) or source.get("origin") != "receipt":
        raise RolloutError("the instance carries no receipted source (import its file with --receipt)")
    row = rows.get(iid)
    if row is None or sha256_bytes(row) != source.get("row_sha256"):
        raise RolloutError("its source row is not in ROWS (the .rows.jsonl that import --receipt wrote)")
    pin = instance.get("pin") or pins.get(iid)
    if not isinstance(pin, dict) or not isinstance(pin.get("ref"), str) or "@sha256:" not in pin["ref"]:
        raise RolloutError(f"no pin by digest (resolve the instances; in Work the operator's are at {OPERATOR_PINS})")
    operator = pins.get(iid)
    if operator is not None and any(pin.get(k) != operator.get(k) for k in ("ref", "index_digest", "amd64_digest")):
        raise RolloutError(f"its pin differs from the operator's in {OPERATOR_PINS}")
    record = (json.dumps({**instance, "pin": pin}, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    home = Path(root) / iid
    home.mkdir(parents=True, exist_ok=True)
    for name, data in (("instance.json", record), ("row.json", row)):
        tmp = home / f".{name}.{os.getpid()}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, home / name)
    return {"id": iid, "source": "outside_pin", "receipts": [source["receipt_id"]], "task_sha256": sha256_bytes(record),
            "image": pin["ref"], "task_generators": instance.get("task_generators") or [], "report_sha256": None}


def cmd_keep(args) -> int:
    instances = read_jsonl(Path(args.instances))
    rows = read_rows(Path(args.rows))
    pins = operator_pins()
    wanted = set(args.instance or [])
    root = Path(getattr(args, "research", None) or RESEARCH) / "environments"
    kept = failed = 0
    for instance in instances:
        iid = instance.get("instance_id") if isinstance(instance, dict) else None
        if wanted and iid not in wanted:
            continue
        try:
            line = keep_instance(instance, rows, pins, root)
        except RolloutError as error:
            print(f"rollouts.py keep: {iid}: {error}", file=sys.stderr)
            failed += 1
            continue
        print(json.dumps(line, separators=(",", ":")))
        kept += 1
    missing = wanted - {i.get("instance_id") for i in instances if isinstance(i, dict)}
    for iid in sorted(missing):
        print(f"rollouts.py keep: {iid}: not in {args.instances}", file=sys.stderr)
    return 0 if kept and not failed and not missing else 1


# Image pins (resolve).

MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")


def split_image(image: str) -> tuple[str, str, str]:
    """(registry, repository, tag) of a normalized tag reference."""
    registry, rest = image.split("/", 1)
    if "@" in rest:
        raise RolloutError(f"{image}: give a tag, resolve pins it to a digest")
    repository, _, tag = rest.rpartition(":")
    return registry, repository, tag


class Registry:
    """A pull only client of a registry's distribution API (the image gate):
    ``base`` is ``https://HOST``, ``prefix`` the gate's path key (or empty).
    Anonymous bearer challenges are answered, as a public registry asks."""

    def __init__(self, base: str, prefix: str = "", timeout: float = 60.0, opener=None, gate: bool = True):
        self.base = base.rstrip("/")
        self.prefix = prefix.strip("/")
        self.gate = gate  # the gate names <key>/<registry>/<repository>; a registry itself only <repository>
        self.timeout = timeout
        # Work's only way out is the harness's CONNECT proxy (HTTPS_PROXY); a direct connection has no
        # network there (readiness C7 live check: "Temporary failure in name resolution").
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler())
        self._tokens: dict[str, str] = {}

    @classmethod
    def from_gate(cls, value: str) -> "Registry":
        value = value.strip()
        if "://" in value:
            parsed = urllib.parse.urlparse(value)
            return cls(f"{parsed.scheme}://{parsed.netloc}", parsed.path)
        host, _, key = value.partition("/")
        return cls("https://" + host, key)

    def _name(self, registry: str, repository: str) -> str:
        return "/".join(p for p in (self.prefix, registry if self.gate else "", repository) if p)

    def shown(self, text: str) -> str:
        """The text with the gate's path key masked: the harness redacts D153_IMAGE_GATE's exact value
        (HOST/KEY), and a registry URL spells HOST/v2/KEY/..., so the key would reach messages and records
        (readiness C7 live check: it reached research/rollouts/*.failed.jsonl)."""
        return text.replace(self.prefix, "<key>") if self.prefix else text

    def get(self, name: str, kind: str, ref: str, accept: str | None = None) -> tuple[bytes, dict]:
        url = f"{self.base}/v2/{name}/{kind}/{ref}"
        for _ in range(2):
            headers = {"Accept": accept} if accept else {}
            if name in self._tokens:
                headers["Authorization"] = "Bearer " + self._tokens[name]
            request = urllib.request.Request(url, headers=headers)
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    return response.read(), {k.lower(): v for k, v in response.headers.items()}
            except urllib.error.HTTPError as error:
                challenge = error.headers.get("WWW-Authenticate", "") if error.headers else ""
                if error.code == 401 and challenge.lower().startswith("bearer") and name not in self._tokens:
                    self._tokens[name] = self._token(challenge)
                    continue
                raise RolloutError(self.shown(f"GET {url}: HTTP {error.code} {error.read()[:300]!r}")) from None
            except (urllib.error.URLError, OSError) as error:
                hint = ("" if "Tunnel connection failed" not in str(error) and "name resolution" not in str(error)
                        else " (Work reaches the network only through the harness proxy, which admits the agent "
                             f"route's host alone: the operator resolves the pins outside Work into {OPERATOR_PINS})")
                raise RolloutError(self.shown(f"GET {url}: {error}{hint}")) from None
        raise RolloutError(self.shown(f"GET {url}: unauthorized"))

    def _token(self, challenge: str) -> str:
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        query = urllib.parse.urlencode({k: v for k, v in fields.items() if k in ("service", "scope")})
        try:
            with self.opener.open(fields["realm"] + "?" + query, timeout=self.timeout) as response:
                data = json.loads(response.read())
        except (KeyError, ValueError, urllib.error.URLError, OSError) as error:
            raise RolloutError(self.shown(f"token {fields.get('realm')}: {error}")) from None
        return data.get("token") or data.get("access_token") or ""

    def pin(self, image: str) -> dict:
        """The image pin of a tag reference (images.json entry fields)."""
        registry, repository, tag = split_image(image)
        name = self._name(registry, repository)
        body, headers = self.get(name, "manifests", tag, MANIFEST_ACCEPT)
        index_digest = "sha256:" + sha256_bytes(body)
        manifest = json.loads(body)
        media = manifest.get("mediaType") or headers.get("content-type", "").split(";")[0]
        amd64 = index_digest
        if media in INDEX_TYPES or "manifests" in manifest:
            children = [m for m in manifest.get("manifests") or []
                        if (m.get("platform") or {}).get("architecture") == "amd64"
                        and (m.get("platform") or {}).get("os") == "linux"]
            if not children:
                raise RolloutError(f"{image}: the index has no linux/amd64 image")
            amd64 = children[0]["digest"]
            body, _ = self.get(name, "manifests", amd64, MANIFEST_ACCEPT)
            if "sha256:" + sha256_bytes(body) != amd64:
                raise RolloutError(f"{image}: the linux/amd64 manifest does not match its digest")
            manifest = json.loads(body)
        config_digest = (manifest.get("config") or {}).get("digest")
        if not config_digest:
            raise RolloutError(f"{image}: the manifest names no config")
        blob, _ = self.get(name, "blobs", config_digest)
        if "sha256:" + sha256_bytes(blob) != config_digest:
            raise RolloutError(f"{image}: the config blob does not match its digest")
        config = json.loads(blob)
        inner = config.get("config") or {}
        history = " ".join(str(h.get("created_by") or "") for h in config.get("history") or [])
        return {
            "ref": f"{registry}/{repository}@{index_digest}",
            "index_digest": index_digest,
            "amd64_digest": amd64,
            "env": [str(e) for e in inner.get("Env") or []],
            "workdir": inner.get("WorkingDir") or "/testbed/",
            "kind": "swe",
            "source_tag": image,
            "python311_hint": "py311" in history,
        }


def read_pins(path: Path) -> dict:
    """instance_id -> pin of a pins file: JSON lines with ``instance_id`` and ``pin`` (what ``resolve``
    writes, with ``--out`` and with ``--source``) or one JSON object instance_id -> pin."""
    try:
        whole = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError:
        whole = None
    if isinstance(whole, dict) and not {"instance_id", "pin"} <= set(whole):
        rows = [{"instance_id": key, "pin": value} for key, value in whole.items()]
    else:
        rows = read_jsonl(Path(path))
    pins: dict[str, dict] = {}
    for row in rows:
        iid, pin = (row.get("instance_id"), row.get("pin")) if isinstance(row, dict) else (None, None)
        if not isinstance(iid, str) or not isinstance(pin, dict):
            raise RolloutError(f"{path}: every line needs an instance_id and a pin object")
        if iid in pins:
            raise RolloutError(f"{path}: {iid} is pinned twice")
        pins[iid] = pin
    return pins


def operator_pins() -> dict:
    """The pins the operator resolved outside Work and bound at ``OPERATOR_PINS`` (empty when absent)."""
    return read_pins(OPERATOR_PINS) if OPERATOR_PINS.is_file() else {}


def given_pin(instance: dict, pin: dict) -> dict:
    """A pin resolved elsewhere, checked against the instance: it must be of the instance's own image."""
    tag = pin.get("source_tag")
    if tag is not None and tag != instance.get("image"):
        raise RolloutError(f"the given pin is of {tag}, the instance names {instance.get('image')}")
    return pin


def dataset_instances(args) -> tuple[list[dict], list[dict]]:
    """``resolve --source KIND FILE``: the instance_id and image of every row of a dataset file, through the
    adapter of ``import`` (no receipt, no screens: only pins leave this command)."""
    instances, failed, seen = [], [], set()
    for number, row in enumerate(iter_file_rows(Path(args.instances))):
        iid = row.get("instance_id") if isinstance(row, dict) else None
        try:
            if row is None:
                raise RolloutError("the row does not decode")
            instance = make_instance(row, args.source)
            if instance["instance_id"] in seen:
                raise RolloutError("duplicate instance_id")
        except (RolloutError, ValueError, KeyError) as error:
            failed.append({"row": number, "instance_id": iid, "reason": str(error)})
            continue
        seen.add(instance["instance_id"])
        instances.append({"instance_id": instance["instance_id"], "image": instance["image"]})
    return instances, failed


def cmd_resolve(args) -> int:
    source = getattr(args, "source", None)
    if source:
        instances, failed = dataset_instances(args)
    else:
        instances, failed = read_jsonl(Path(args.instances)), []
    if args.pins:
        given, origin = read_pins(Path(args.pins)), args.pins
    elif OPERATOR_PINS.is_file():
        given, origin = operator_pins(), str(OPERATOR_PINS)
    else:
        given, origin = {}, None
    registry = None
    if origin is None or args.registry:
        value = args.registry or os.environ.get(dev_tool().GATE_ENV, "")
        if not value or value == dev_tool().DIRECT:
            raise RolloutError(f"resolve needs the image gate: set {dev_tool().GATE_ENV} or give --registry "
                               f"(in Work the operator provides the pins at {OPERATOR_PINS})")
        registry = Registry.from_gate(value)
    out, no_hint = [], 0
    for instance in instances:
        try:
            pin = given.get(instance["instance_id"])
            if pin is not None:
                given_pin(instance, pin)
            elif registry is not None:
                pin = registry.pin(instance["image"])
            else:
                raise RolloutError(f"no pin in {origin} (the operator resolves every instance of a dataset "
                                   "outside Work: rollouts.py resolve --source KIND FILE)")
            check_pin(instance["instance_id"], pin)
        except (RolloutError, ValueError, KeyError) as error:
            reason = registry.shown(str(error)) if registry is not None else str(error)
            failed.append({"instance_id": instance.get("instance_id"), "reason": reason})
            continue
        no_hint += not pin.get("python311_hint", True)
        out.append({"instance_id": instance["instance_id"], "image": instance["image"], "pin": pin}
                   if source else {**instance, "pin": pin})
    path = Path(args.out)
    write_jsonl(path, out)
    write_jsonl(path.with_name(path.name + ".failed.jsonl"), failed)
    print(json.dumps({"resolved": len(out), "failed": len(failed), "out": str(path), "pins_from": origin,
                      "without_py311_hint": no_hint}, sort_keys=True))
    if no_hint:
        print(f"rollouts.py: {no_hint} image(s) show no Miniconda py311 build step in their history; run gives their "
              f"sandboxes the bundled CPython 3.11 ({SANDBOX_PYTHON_ENV} or the image's copy, bootstrap.json "
              "sandbox_python)", file=sys.stderr)
    return 0 if out else 1


def check_pin(task: str, pin: dict) -> None:
    entry = {k: v for k, v in pin.items() if k != "python311_hint"}
    dev_tool()._lib_module("pins").PinTable.from_mapping({task: entry}, "rollout pin")


# Task directories.


def dedent(text: str) -> str:
    """``textwrap.dedent`` as Python 3.12 and earlier define it (only space
    and tab only lines are blanked), which the Harbor SWE-bench adapter used
    (checked on all 50 mini tasks: instruction.md is
    ``dedent(problem_statement).strip()`` plus a newline)."""
    text = re.sub(r"(?m)^[ \t]+$", "", text)
    margin = None
    for indent in re.findall(r"(?m)(^[ \t]*)(?:[^ \t\n])", text):
        if margin is None or margin.startswith(indent):
            margin = indent
        elif not indent.startswith(margin):
            for i, (x, y) in enumerate(zip(margin, indent)):
                if x != y:
                    margin = margin[:i]
                    break
    if margin:
        text = re.sub(r"(?m)^" + margin, "", text)
    return text


def instruction_text(instance: dict) -> str:
    return dedent(instance["problem_statement"]).strip() + "\n"


def test_command(instance: dict) -> str:
    if instance.get("test_selection") == "suite":  # SWE-smith: the profile's whole suite (min_testing False)
        return instance["test_cmd"]
    if instance.get("test_selection") == "mypy_cases":
        cases = MYPY_CASES.findall(instance["test_patch"])
        return f"{instance['test_cmd']} {shlex.quote(' or '.join(cases))}"
    return " ".join([instance["test_cmd"].rstrip(), *(shlex.quote(d) for d in test_files(instance["test_patch"]))])


def swe_smith_test_files(instance: dict) -> list[str]:
    """PythonProfile.get_test_files: the files of the FAIL_TO_PASS tests, then those of the PASS_TO_PASS tests
    (each sorted, without duplicates)."""
    def files(tests):
        return sorted({t.split("::", 1)[0] for t in tests})

    return files(instance["FAIL_TO_PASS"]) + files(instance["PASS_TO_PASS"])


def test_script(instance: dict, workdir: str, *, tests: str = SANDBOX_TESTS, logs: str = SANDBOX_LOGS,
                python: str = SANDBOX_PYTHON, conda_env: str = CONDA_ENV) -> str:
    grade = GRADE_SH
    for key, value in (("__TESTS__", tests), ("__LOGS__", logs), ("__PYTHON__", shlex.quote(python)),
                       ("__WORK_PYTHON__", shlex.quote(WORK_SANDBOX_PYTHON))):
        grade = grade.replace(key, value)
    if instance.get("source_kind") == "swe-smith":
        files = swe_smith_test_files(instance)
        revert = (f"git checkout -- {' '.join(shlex.quote(f) for f in files)} || true" if files else ":")
        script = SWE_SMITH_TEST_SH
        for key, value in (("__REVERT__", revert), ("__TEST_COMMAND__", test_command(instance)),
                           ("__WORKDIR__", shlex.quote(workdir)), ("__GRADE__", grade)):
            script = script.replace(key, value)
        return script
    modified = MODIFIED_FILES.findall(instance["test_patch"])
    reset = (f"git checkout {instance['base_commit']} -- {' '.join(shlex.quote(f) for f in modified)} || true"
             if modified else ":")
    commands = "\n".join(instance.get("eval_commands") or []) or ":"
    script = TEST_SH
    for key, value in (("__EVAL_COMMANDS__", commands), ("__RESET__", reset),
                       ("__TEST_COMMAND__", test_command(instance)), ("__WORKDIR__", shlex.quote(workdir)),
                       ("__CONDA_ENV__", shlex.quote(conda_env)), ("__TESTS__", tests), ("__GRADE__", grade)):
        script = script.replace(key, value)
    return script


def grade_config(instance: dict) -> dict:
    return {key: instance[key] for key in ("instance_id", "repo", "base_commit", "version", "FAIL_TO_PASS",
                                           "PASS_TO_PASS", "log_parser")}


def stage_task(instance: dict, target: Path, **paths) -> Path:
    """One Harbor task directory: instruction, task.toml, Dockerfile, tests."""
    task = target / instance["instance_id"]
    if task.exists():
        shutil.rmtree(task)
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text(instruction_text(instance), encoding="utf-8")
    workdir = instance.get("workdir") or (instance.get("pin") or {}).get("workdir") or "/testbed/"
    (task / "task.toml").write_text(task_toml(workdir), encoding="utf-8")
    base = dev_tool()._lib_module("layers").expected_image_tag(instance["instance_id"])
    (task / "environment" / "Dockerfile").write_text(LAYER_DOCKERFILE.format(base=base), encoding="utf-8")
    script = task / "tests" / "test.sh"
    paths.setdefault("conda_env", instance.get("conda_env") or CONDA_ENV)
    script.write_text(test_script(instance, workdir.rstrip("/") or "/", **paths), encoding="utf-8")
    script.chmod(0o755)
    (task / "tests" / "test.patch").write_text(instance["test_patch"], encoding="utf-8")
    (task / "tests" / "config.json").write_text(json.dumps(grade_config(instance), indent=1, sort_keys=True) + "\n",
                                                encoding="utf-8")
    shutil.copyfile(GRADER, task / "tests" / "grade.py")
    return task


def task_toml(workdir: str) -> str:
    """task.toml of a staged task; a repository outside /testbed (a generic row's ``workdir``) is named as
    the environment's workdir, which NeMo Evaluator's Harbor environment takes before the Dockerfile's WORKDIR, so
    the sandboxes, the agent and the workspace capture all work there."""
    workdir = workdir.rstrip("/") or "/"
    if workdir == "/testbed":
        return TASK_TOML
    return TASK_TOML + f"workdir = {json.dumps(workdir)}\n"


def registry_document(tasks: list[str]) -> list[dict]:
    return [{"name": DATASET_NAME, "version": DATASET_VERSION,
             "description": "outside SWE tasks staged by rollouts.py (never downloaded)",
             "tasks": [{"name": t, "git_url": REGISTRY_GIT_URL, "git_commit_id": "0" * 40, "path": f"tasks/{t}"}
                       for t in tasks]}]


def gated_pins(instances: list[dict], prefix: str | None) -> dict:
    out = {}
    for instance in instances:
        entry = {k: v for k, v in instance["pin"].items() if k != "python311_hint"}
        if prefix:
            entry["upstream"] = {"ref": entry["ref"]}
            entry["ref"] = f"{prefix}/{entry['ref']}"
        out[instance["instance_id"]] = entry
    dev_tool()._lib_module("pins").PinTable.from_mapping(out, "rollout pins")
    return out


# The recording proxy between the scaffold and the model.


class Upstream:
    kind = "local"

    def call(self, body: dict, seq: int) -> tuple[int, bytes, dict]:
        raise NotImplementedError


class LocalUpstream(Upstream):
    """A model server on this node (vLLM, or SGLang serving a staged teacher);
    each call carries a seed, and ``max_tokens`` when one is given."""

    kind = "local"

    def __init__(self, chat_url: str, api_key: str | None = None, seed: int = 0, timeout: float = 3600.0,
                 max_tokens: int | None = None):
        self.chat_url = chat_url
        self.api_key = api_key
        self.seed = seed
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, body: dict, seq: int) -> tuple[int, bytes, dict]:
        body = {**body, "seed": self.seed + seq}
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        request = urllib.request.Request(self.chat_url, data=json.dumps(body).encode("utf-8"), headers=headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.status, response.read(), {"seed": body["seed"]}
        except urllib.error.HTTPError as error:
            return error.code, error.read(), {"seed": body["seed"]}
        except (urllib.error.URLError, OSError) as error:
            return 502, json.dumps({"error": {"message": f"model server: {error}"}}).encode(), {}


def retryable(error: BaseException) -> bool:
    """Whether a failed teacher call is posted again: the call got no answer (TRANSPORT_ERRORS, or a URLError
    whose reason is a socket or TLS error) or its first ``HTTP <status>`` (the gateway client's EgressError
    names the status before the answer's body) is one of RETRY_CODES. Every other failure is final: an egress
    policy refusal (the gateway's or the CONNECT proxy's) or another 4xx, a certificate that does not verify, a
    receipt that does not check, a malformed answer (ValueError) or a local file error."""
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}" in RETRY_CODES
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        # Work reaches the gateway through the harness's CONNECT proxy (HTTPS_PROXY), whose answer http.client
        # raises as OSError("Tunnel connection failed: <status> <reason>"): its refusal (403) stays final, its
        # 502 (no connection to the gateway) is posted again, like the gateway's own statuses.
        tunnel = re.match(r"Tunnel connection failed: (\d{3})\b", str(reason))
        if tunnel:
            return f"HTTP {tunnel.group(1)}" in RETRY_CODES
        return isinstance(reason, OSError) and not isinstance(reason, ssl.SSLCertVerificationError)
    if isinstance(error, ValueError):  # a malformed answer, or a certificate that does not verify
        return False
    if isinstance(error, TRANSPORT_ERRORS):
        return True
    status = re.search(r"\bHTTP \d{3}\b", str(error))
    return status is not None and status.group(0) in RETRY_CODES


class TeacherUpstream(Upstream):
    """An API teacher route of the egress gateway, through egress.teacher_call
    (signed receipt, exact raw response kept under research/teacher)."""

    kind = "teacher"

    def __init__(self, name: str, gateway=None, max_tokens: int | None = None, retries: int = DEFAULT_RETRIES,
                 backoff: float = BACKOFF_START, cap: float = BACKOFF_CAP, requests_dir: Path | None = None,
                 call=None, sleep=time.sleep, jitter=random.random):
        if name not in TEACHERS:
            raise RolloutError(f"--teacher {name!r} is not one of {sorted(TEACHERS)}")
        self.name = name
        self.model = TEACHERS[name]
        self.gateway = gateway
        self.max_tokens = max_tokens
        self.retries = retries
        self.backoff = backoff
        self.cap = cap
        self.requests_dir = requests_dir
        self._call = call or egress().teacher_call
        self._sleep = sleep
        self._jitter = jitter

    def wait(self, attempt: int) -> float:
        """The wait before retry ``attempt`` (0 first): between half and all of the doubled, capped backoff."""
        ceiling = min(self.backoff * 2 ** attempt, self.cap)
        return ceiling / 2 + self._jitter() * ceiling / 2

    def prepare(self, body: dict) -> dict:
        body = {k: v for k, v in body.items() if k not in TEACHER_DROPPED_KEYS}
        body["model"] = self.model
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        return body

    def call(self, body: dict, seq: int) -> tuple[int, bytes, dict]:
        if body.get("stream"):
            return 400, json.dumps({"error": {"message": "teacher routes answer complete JSON; the scaffold asked "
                                                         "for a stream"}}).encode(), {}
        request = json.dumps(self.prepare(body)).encode("utf-8")
        for attempt in range(self.retries + 1):
            try:
                _response, receipt = self._call(self.gateway, self.name, request)
            except Exception as error:  # noqa: BLE001 (EgressError and transport errors)
                message = str(error) or type(error).__name__
                if attempt < self.retries and retryable(error):
                    self._sleep(self.wait(attempt))
                    continue
                code = 429 if "HTTP 429" in message else 502
                return code, json.dumps({"error": {"message": f"teacher route: {message[:500]}"}}).encode(), {}
            rid = receipt["id"]
            research = Path(getattr(self.gateway, "research", None) or RESEARCH)
            raw = (research / "teacher" / f"{rid}.json").read_bytes()
            kept = research / "teacher" / f"{rid}.request.json"
            if self.requests_dir is not None and kept.is_file():
                self.requests_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(kept), str(self.requests_dir / f"{rid}.request.json"))
            return 200, raw, {"receipt_id": rid, "teacher": self.name, "model": receipt.get("model"),
                              "attempts": attempt + 1}
        raise AssertionError("unreachable")


def session_of(key: str | None) -> str | None:
    """The attempt's session id from the ledger tag key ``<sid>.<seq:06d>.<8 hex>``."""
    if not key:
        return None
    parts = key.rsplit(".", 2)
    if len(parts) == 3 and re.fullmatch(r"\d{6}", parts[1]) and re.fullmatch(r"[0-9a-f]{8}", parts[2]):
        return parts[0]
    return None


class Recorder:
    """calls.jsonl plus the exact request and response bytes of every call
    (gzip) under ``<run>/calls/``."""

    def __init__(self, root: Path):
        self.root = root
        self.dir = root / "calls"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log = root / "calls.jsonl"
        self._lock = threading.Lock()
        self._seq = 0

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def keep(self, seq: int, kind: str, data: bytes) -> str:
        path = self.dir / f"{seq:07d}.{kind}.json.gz"
        with gzip.open(path, "wb", compresslevel=1) as stream:
            stream.write(data)
        return str(path.relative_to(self.root))

    def write(self, record: dict) -> None:
        line = json.dumps(record, sort_keys=True) + "\n"
        with self._lock, open(self.log, "a", encoding="utf-8") as stream:
            stream.write(line)


def load_calls(root: Path) -> list[dict]:
    path = root / "calls.jsonl"
    return read_jsonl(path) if path.is_file() else []


def read_kept(root: Path, rel: str) -> bytes:
    with gzip.open(root / rel, "rb") as stream:
        return stream.read()


class ModelProxy:
    """A loopback OpenAI compatible endpoint that records every call and
    hands it to the upstream (``/v1/models`` lists the served name)."""

    def __init__(self, upstream: Upstream, recorder: Recorder, served_name: str, host: str = "127.0.0.1"):
        self.upstream = upstream
        self.recorder = recorder
        self.served_name = served_name
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # quiet
                pass

            def _send(self, status: int, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.rstrip("/").endswith("/models"):
                    self._send(200, json.dumps({"object": "list", "data": [
                        {"id": proxy.served_name, "object": "model", "owned_by": "d153-rollouts"}]}).encode())
                else:
                    self._send(404, b'{"error":{"message":"not found"}}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length)
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    self._send(404, b'{"error":{"message":"not found"}}')
                    return
                status, out = proxy.handle(data, self.headers.get("x-request-id"))
                self._send(status, out)

        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="d153-rollout-proxy", daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def start(self) -> "ModelProxy":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def handle(self, data: bytes, key: str | None) -> tuple[int, bytes]:
        seq = self.recorder.next_seq()
        started = time.time()
        record = {"seq": seq, "key": key, "sid": session_of(key), "t": round(started, 3),
                  "upstream": self.upstream.kind, "request_sha256": sha256_bytes(data),
                  "request": self.recorder.keep(seq, "request", data)}
        try:
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError as error:
            status, out, meta = 400, json.dumps({"error": {"message": f"request is not JSON: {error}"}}).encode(), {}
        else:
            try:
                status, out, meta = self.upstream.call(body, seq)
            except Exception as error:  # noqa: BLE001 (a failed call answers 502, the run goes on)
                status, out, meta = 502, json.dumps({"error": {"message": f"{type(error).__name__}: {error}"}}).encode(), {}
        record.update({"status": status, "seconds": round(time.time() - started, 3),
                       "response_sha256": sha256_bytes(out), "response": self.recorder.keep(seq, "response", out),
                       **meta})
        if status == 200:
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                usage = json.loads(out).get("usage") or {}
                record["usage"] = {k: int(usage.get(k) or 0) for k in ("prompt_tokens", "completion_tokens")}
        self.recorder.write(record)
        return status, out


# run


@dataclass
class RunSpec:
    upstream: Upstream
    served_name: str
    generator: dict


def load_resolved(path: Path, wanted: list[str] | None, limit: int | None) -> list[dict]:
    instances = read_jsonl(path)
    by_id = {i.get("instance_id"): i for i in instances}
    if wanted:
        missing = [w for w in wanted if w not in by_id]
        if missing:
            raise RolloutError(f"{missing} are not in {path}")
        instances = [by_id[w] for w in wanted]
    if limit:
        instances = instances[:limit]
    policy = load_policy()
    screens = integrity().Screens(policy)
    operator = operator_pins()
    for instance in instances:
        if instance.get("format") != FORMAT:
            raise RolloutError(f"{instance.get('instance_id')}: not an instance record of rollouts.py import")
        pinned = operator.get(instance.get("instance_id"))
        if pinned is not None:
            try:
                given_pin(instance, pinned)
            except RolloutError as error:
                raise RolloutError(f"{instance['instance_id']}: {error} ({OPERATOR_PINS})") from None
            if instance.get("pin") is None:
                instance["pin"] = pinned
            elif instance["pin"] != pinned:
                raise RolloutError(f"{instance['instance_id']}: its pin differs from the operator's {OPERATOR_PINS}")
        if not isinstance(instance.get("pin"), dict):
            raise RolloutError(f"{instance['instance_id']}: no image pin (run rollouts.py resolve first"
                               + (f"; {OPERATOR_PINS} has none for it)" if operator else ")"))
        check_pin(instance["instance_id"], instance["pin"])
        try:
            task_runtime(instance)
        except RolloutError as error:
            raise RolloutError(f"{instance['instance_id']}: {error}") from None
        reasons = screen_instance(instance, policy, screens)
        if reasons:
            raise RolloutError(f"{instance['instance_id']}: refused by the screens: {','.join(reasons)}")
    if not instances:
        raise RolloutError("no instance chosen")
    return instances


def run_config(run, *, served_name: str, chat_url: str, repeats: int, concurrency: int | None, generator: dict):
    """The shard config of the Gym recipe (configgen, the mini split's
    settings) on the staged outside dataset, with the run's limits (the
    official ones unless the run asked for others)."""
    import yaml

    d = dev_tool()
    configgen = d._lib_module("configgen")
    raw = configgen.build_raw("swe", d.DATASET_KEY, repeats, 0, run.nel_out, served_name)
    d.check_official(raw, configgen.SERVICE)
    raw["services"][configgen.SERVICE]["url"] = chat_url
    bench = raw["benchmarks"][0]
    bench["name"] = DATASET_URI
    changes = ["benchmarks.0.name: the staged outside dataset", "services.nemotron.url: the recording proxy"]
    changes += d.apply_settings(raw, configgen.SERVICE, run.settings, label="generation limit")
    if concurrency is not None:
        bench["max_concurrent"] = concurrency
        bench["sandbox"]["concurrency"] = concurrency
        changes.append(f"benchmarks.0.max_concurrent and sandbox.concurrency: {concurrency}")
    raw["_d153"]["rollouts"] = {"tool": "environment/tools/rollouts.py", "tasks": list(run.tasks),
                                "changes": changes, "generator": generator, **generation_record(run.settings)}
    path = run.nel_out / configgen.CONFIG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False,
                                   width=1 << 20), encoding="utf-8")
    return path


def generation_record(settings: dict | None = None) -> dict:
    """What a rollout run and its config say about their per trial limits: ``official`` true for the
    official ones, else false with what they are for."""
    d = dev_tool()
    settings = dict(d.OFFICIAL_SETTINGS if settings is None else settings)
    record = {"official": settings == d.OFFICIAL_SETTINGS, "settings": settings}
    if not record["official"]:
        record["generation_limits"] = ("per trial limits other than the official ones, chosen for data generation "
                                       "(run, export); a trial's reward here is not the evaluation's")
    return record


def run_layers(run, instances: list[dict], layers_dir: str) -> str:
    """A run local layers directory: links to every artifact of ``layers_dir`` and its ``layers.json`` with
    one ``tasks`` entry per staged instance (the digest of its staged environment, variant std), so that the
    sandbox backend plans and applies the same runtime layers as for a SWE-bench Verified task."""
    layers = dev_tool()._lib_module("layers")
    base = Path(layers_dir)
    doc = json.loads((base / "layers.json").read_text(encoding="utf-8"))
    target = run.root / "layers"
    target.mkdir(exist_ok=False)
    for entry in base.iterdir():
        if entry.name != "layers.json":
            (target / entry.name).symlink_to(entry.resolve())
    tasks = dict(doc.get("tasks") or {})
    for instance in instances:
        iid = instance["instance_id"]
        if iid in tasks:
            raise RolloutError(f"{iid} is a SWE-bench Verified task")
        env_dir = run.root / "harbor_datasets" / CACHE_DIR / iid / "environment"
        tasks[iid] = {"env_sha256": layers.env_dir_digest(env_dir), "variant": "std"}
    doc["tasks"] = tasks
    write_json(target / "layers.json", doc)
    return str(target)


def run_mirror(run, instances: list[dict], mirror_dir: str) -> str:
    """A run local verify mirror directory: links to every entry of ``mirror_dir`` and its lock with one
    ``instances`` entry per staged instance that names no file, so the sandbox backend's verify sandbox starts
    its loopback mirror for an outside task as for a SWE-bench Verified task (the staged test.sh grades with
    swe_grade.py in the image's own environment and downloads nothing). Readiness C8 live check: without it
    every verify sandbox failed with "MirrorError: <id>: not in the verify mirror lock"."""
    pymirror = dev_tool()._lib_module("pymirror")
    base = Path(mirror_dir)
    lock = json.loads((base / pymirror.LOCK_NAME).read_text(encoding="utf-8"))
    target = run.root / "pymirror"
    target.mkdir(exist_ok=False)
    for entry in base.iterdir():
        if entry.name != pymirror.LOCK_NAME:
            (target / entry.name).symlink_to(entry.resolve())
    entries = dict(lock.get("instances") or {})
    for instance in instances:
        iid = instance["instance_id"]
        if iid in entries:
            raise RolloutError(f"{iid} is a SWE-bench Verified task")
        entries[iid] = {"files": [], "ghraw": [], "python": [], "parser": False,
                        "repo": instance.get("repo"), "version": instance.get("version")}
    lock["instances"] = entries
    pymirror.check_lock(lock)
    write_json(target / pymirror.LOCK_NAME, lock)
    return str(target)


def bootstrap_path() -> Path | None:
    """bootstrap.json: beside this tool (the image) or in its parent (the repository)."""
    for candidate in (HERE / "bootstrap.json", HERE.parent / "bootstrap.json"):
        if candidate.is_file():
            return candidate
    return None


def needs_sandbox_python(instance: dict) -> bool:
    """Whether the instance's image is known to lack /opt/miniconda3/bin/python3.11 (its source, or a pin whose
    image history shows no Miniconda py311 build step)."""
    return (instance.get("source_kind") in ("swe-smith", "swe-rebench")
            or (instance.get("pin") or {}).get("python311_hint") is False)


def sandbox_python(instances: list[dict]) -> dict | None:
    """The bundled CPython 3.11 for the Work backend (``work.sandbox_python``): the pin of bootstrap.json
    ``sandbox_python`` and the archive ``$D153_SANDBOX_PYTHON`` names, else the image's copy at the pin's path,
    checked by size and sha256. None when there is none; RolloutError when an instance needs it, or when the
    archive differs from its pin."""
    needed = [i["instance_id"] for i in instances if needs_sandbox_python(i)]
    path = bootstrap_path()
    pin = (json.loads(path.read_text(encoding="utf-8")) if path else {}).get("sandbox_python")
    if not isinstance(pin, dict):
        if needed:
            raise RolloutError(f"{needed[:3]} need the bundled CPython 3.11, and bootstrap.json has no sandbox_python "
                               "pin here (an image built before readiness C14)")
        return None
    archive = Path(os.environ.get(SANDBOX_PYTHON_ENV) or pin["path"])
    if not archive.is_file():
        if needed:
            raise RolloutError(f"{needed[:3]} need the bundled CPython 3.11: {archive} is missing (rebuild the image, "
                               f"or name a copy of {pin['url']} in {SANDBOX_PYTHON_ENV})")
        return None
    if archive.stat().st_size != pin["size"] or sha256_file(archive) != pin["sha256"]:
        raise RolloutError(f"{archive} differs from bootstrap.json sandbox_python (sha256 {pin['sha256']})")
    return {"path": str(archive.resolve()), "sha256": pin["sha256"], "version": "3.11"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def work_config(instances: list[dict], python: dict | None) -> dict:
    """The ``work`` block of the run's backend config (the Work copy of d153nel/backend.py)."""
    work = {"format": 1, "tasks": {i["instance_id"]: task_runtime(i) for i in instances}}
    if python is not None:
        work["sandbox_python"] = python
    return work


def prepare_run(run, instances: list[dict], prefix: str | None, layers_dir: str, mirror_dir: str) -> dict:
    d = dev_tool()
    python = sandbox_python(instances)
    target = run.root / "harbor_datasets" / CACHE_DIR
    for instance in instances:
        stage_task(instance, target)
    write_jsonl(run.root / "instances.jsonl", instances)
    registry = write_json(run.root / "registry.json", registry_document(run.tasks))
    for name in ("registry_overrides", "task_overlays", "home"):
        (run.root / name).mkdir(exist_ok=True)
    pins = write_json(run.root / "images.json", gated_pins(instances, prefix))
    for instance in instances:
        run.workdir[instance["instance_id"]] = instance.get("workdir") or instance["pin"]["workdir"]
    run.records.mkdir(exist_ok=True)
    layers_dir = run_layers(run, instances, layers_dir)
    mirror_dir = run_mirror(run, instances, mirror_dir)
    config = d.backend_config(run, layers_dir, mirror_dir, pins)
    config["work"] = work_config(instances, python)
    backend = write_json(run.root / "backend-config.json", config)
    return {"registry": registry, "overrides": run.root / "registry_overrides",
            "overlays": run.root / "task_overlays", "pins": pins, "backend": backend}


def trial_costs(summary: dict, calls: list[dict]) -> dict:
    """Per trial calls and tokens of the proxy's record, joined by session."""
    by_sid: dict[str, list[dict]] = {}
    for call in calls:
        by_sid.setdefault(call.get("sid") or "", []).append(call)
    totals = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "failed_calls": 0}
    for trial in summary.get("results") or []:
        mine = by_sid.get(trial.get("session") or "", [])
        trial["proxy_calls"] = len(mine)
        trial["proxy_failed_calls"] = sum(1 for c in mine if c.get("status") != 200)
        trial["receipts"] = [c["receipt_id"] for c in mine if c.get("receipt_id")]
        for key in ("prompt_tokens", "completion_tokens"):
            trial[f"proxy_{key}"] = sum((c.get("usage") or {}).get(key, 0) for c in mine)
    for call in calls:
        totals["calls"] += 1
        totals["failed_calls"] += call.get("status") != 200
        for key in ("prompt_tokens", "completion_tokens"):
            totals[key] += (call.get("usage") or {}).get(key, 0)
    trials = len(summary.get("results") or [])
    resolved = sum(1 for t in summary.get("results") or [] if isinstance(t.get("reward"), (int, float))
                   and t["reward"] >= 1.0)
    totals.update({"trials": trials, "resolved": resolved,
                   "calls_per_trial": round(totals["calls"] / trials, 1) if trials else None,
                   "tokens_per_resolved_trajectory": round((totals["prompt_tokens"] + totals["completion_tokens"])
                                                           / resolved) if resolved else None})
    return totals


def staged_teacher(name: str, policy=None) -> dict:
    """The staged weights of a self hosted teacher as a row names them (the data policy's repo and revision)
    and where the operator staged them; RolloutError when the teacher has no self hosted route."""
    module = integrity()
    if "self_hosted" not in module.TEACHER_ROUTES.get(name, ()):
        raise RolloutError(f"--route self_hosted: {name} has no self hosted route (teachers with one: "
                           f"{sorted(n for n, r in module.TEACHER_ROUTES.items() if 'self_hosted' in r)})")
    try:
        entry, staged = module.staged_spec(policy or load_policy(), name)
    except module.Infrastructure as error:
        raise RolloutError(str(error)) from None
    return {"repo": entry["repo"], "revision": staged["revision"], "path": staged["path"]}


def served_entry(base: str, served: str, api_key: str | None = None, timeout: float = 15.0) -> dict:
    """{id, root} of the served model as the server lists it at ``<base>/models`` (asked without a proxy);
    RolloutError when the server does not answer or does not list it."""
    request = urllib.request.Request(base + "/models", headers={"Accept": "application/json"})
    if api_key:
        request.add_header("Authorization", "Bearer " + api_key)
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as response:
            data = json.loads(response.read())
        entries = [e for e in data.get("data") or [] if isinstance(e, dict) and e.get("id") == served]
    except (urllib.error.URLError, OSError, ValueError, AttributeError) as error:
        raise RolloutError(f"--route self_hosted: the server at {base} must list its model at /models ({error})") from None
    if not entries:
        raise RolloutError(f"--route self_hosted: the server at {base} does not list {served!r} at /models")
    root = entries[0].get("root")
    return {"id": served, "root": root if isinstance(root, str) else None}


def names_staged(entry: dict, weights: dict) -> bool:
    """Whether a /models entry names the staged weights: its root is the staged path, the repository or a
    directory named as the repository (a copy of the staged weights elsewhere); without a root, its id is the
    staged path or the repository."""
    repo, path = weights["repo"], weights["path"].rstrip("/")
    root = (entry.get("root") or "").rstrip("/")
    if not root:
        return entry["id"].rstrip("/") in (repo, path)
    if root in (repo, path):
        return True
    with contextlib.suppress(OSError):
        if Path(root).resolve() == Path(path).resolve():
            return True
    return Path(root).name.lower() == repo.rsplit("/", 1)[-1].lower()


def make_spec(args) -> RunSpec:
    seed = args.seed if args.seed is not None else secrets.randbelow(1 << 31)
    route = getattr(args, "route", None) or "api"
    if args.teacher and route == "api":
        if args.model_url or args.model_name or args.api_key_env:
            raise RolloutError("--teacher calls the gateway route; leave out --model-url, --model-name and --api-key-env "
                               "(or give --route self_hosted for a teacher you serve yourself)")
        try:
            gateway = egress().Gateway()
        except Exception as error:  # noqa: BLE001 (EgressError: no gateway URL or token)
            raise RolloutError(f"the egress gateway: {error}") from None
        upstream = TeacherUpstream(args.teacher, gateway, max_tokens=args.max_tokens, retries=args.retries)
        return RunSpec(upstream, TEACHERS[args.teacher],
                       {"kind": "teacher", "teacher": args.teacher, "route": "api", "seed": seed})
    if not args.model_url:
        raise RolloutError("give --teacher NAME (an API teacher route), --teacher NAME --route self_hosted "
                           "--model-url URL (a teacher you serve) or --model-url URL (your own model)")
    d = dev_tool()
    if args.teacher:  # route self_hosted
        if args.checkpoint_kind or args.checkpoint_sha256:
            raise RolloutError("--route self_hosted serves a teacher's staged weights; leave out --checkpoint-kind "
                               "and --checkpoint-sha256")
        weights = staged_teacher(args.teacher)
        if args.api_key_env and not os.environ.get(args.api_key_env):
            raise RolloutError(f"--api-key-env {args.api_key_env}: the variable is not set")
        base, chat = d.model_urls(args.model_url)
        key = os.environ.get(args.api_key_env) if args.api_key_env else None
        served = d.served_model(base, args.model_name, key)
        entry = served_entry(base, served, key)
        if not names_staged(entry, weights):
            raise RolloutError(f"--route self_hosted: the server lists {served!r} with root {entry['root']!r}, not the "
                               f"staged weights of {args.teacher} ({weights['path']}, {weights['repo']}); serve them, "
                               f"for example: vllm serve {weights['path']}")
        print(f"rollouts.py: self hosted teacher {args.teacher}: serve the staged weights {weights['repo']} at "
              f"{weights['revision']} from {weights['path']}; the Judge's preflight hashes them, and export cites "
              "them with the seed and every raw output", file=sys.stderr)
        return RunSpec(LocalUpstream(chat, key, seed=seed, max_tokens=args.max_tokens), served,
                       {"kind": "teacher", "teacher": args.teacher, "route": "self_hosted",
                        "model": {"repo": weights["repo"], "revision": weights["revision"]}, "seed": seed,
                        "served": served, "served_root": entry["root"]})
    if args.checkpoint_kind not in SELF_CHECKPOINT_KINDS or not re.fullmatch(
            r"[0-9a-f]{64}", args.checkpoint_sha256 or ""):
        raise RolloutError("a self rollout records its checkpoint: --checkpoint-kind "
                           "released|own_sft_descendant|own_rl_descendant "
                           "and --checkpoint-sha256 (64 hex)")
    if args.api_key_env and not os.environ.get(args.api_key_env):
        raise RolloutError(f"--api-key-env {args.api_key_env}: the variable is not set")
    base, chat = d.model_urls(args.model_url)
    key = os.environ.get(args.api_key_env) if args.api_key_env else None
    served = d.served_model(base, args.model_name, key)
    upstream = LocalUpstream(chat, key, seed=seed, max_tokens=args.max_tokens)
    return RunSpec(upstream, served, {"kind": "self", "checkpoint": {
        "kind": args.checkpoint_kind, "sha256": args.checkpoint_sha256, "base_revision": BASE_REVISION},
        "seed": seed, "model": served})


def ensure_nel(argv: list[str]) -> None:
    """Re-execute this tool with the NeMo Evaluator venv when this interpreter lacks it."""
    if importlib.util.find_spec("nemo_evaluator") is not None and importlib.util.find_spec("yaml") is not None:
        return
    python = dev_tool().nel_python()
    if os.environ.get("D153_ROLLOUTS_REEXEC") == "1" or not Path(python).is_file():
        raise RolloutError(f"NeMo Evaluator is not importable here and {python} is not usable (set D153_NEL_PYTHON)")
    os.execve(python, [python, str(Path(__file__).resolve()), *argv], {**os.environ, "D153_ROLLOUTS_REEXEC": "1"})


def cmd_run(args, argv: list[str]) -> int:
    if args.repeats < 1:
        raise RolloutError("--repeats must be at least 1")
    if args.concurrency is not None and args.concurrency < 1:
        raise RolloutError("--concurrency must be at least 1")
    route = getattr(args, "route", None) or "api"
    if route == "self_hosted" and not (args.teacher and args.model_url):
        raise RolloutError("--route self_hosted needs --teacher NAME and --model-url URL (the server of its staged "
                           "weights)")
    if route == "api" and bool(args.teacher) == bool(args.model_url):
        raise RolloutError("give --teacher NAME (an API teacher route), --teacher NAME --route self_hosted "
                           "--model-url URL (a teacher you serve) or --model-url URL (your own model)")
    instances = load_resolved(Path(args.instances), args.instance, args.limit)
    d = dev_tool()
    settings = d.run_settings(max_iterations=args.max_iterations, run_timeout=args.run_timeout,
                              cmd_timeout=args.cmd_timeout)
    ensure_nel(argv)
    spec = make_spec(args)
    environments = d.grant_environments()
    registries = d.grant_registries(environments)
    prefix = d.image_prefix([i["pin"]["ref"] for i in instances], os.environ.get(d.GATE_ENV), registries)
    concurrency, note = d.rollout_concurrency(args.concurrency, environments)
    layers_dir = args.layers_dir or os.environ.get("D153_LAYERS_DIR") or d.DEFAULT_LAYERS
    mirror_dir = args.mirror_dir or os.environ.get("D153_MIRROR_DIR") or d.DEFAULT_MIRROR
    for label, directory in (("layers", layers_dir), ("mirror", mirror_dir)):
        if not Path(directory).is_dir():
            raise RolloutError(f"the {label} directory {directory} does not exist")
    with contextlib.ExitStack() as stack:
        keep = d.shared_lock(stack)
        root = new_run_dir(args.out)
        keep += d.guard_run(stack, root)
        tasks = [i["instance_id"] for i in instances]
        run = d.Run(root, "rollout", tasks, settings=settings)
        paths = prepare_run(run, instances, prefix, layers_dir, mirror_dir)
        recorder = Recorder(root)
        if isinstance(spec.upstream, TeacherUpstream):
            spec.upstream.requests_dir = root / "teacher-requests"
        proxy = ModelProxy(spec.upstream, recorder, spec.served_name).start()
        try:
            config = run_config(run, served_name=spec.served_name, chat_url=proxy.base_url + "/chat/completions",
                                repeats=args.repeats,
                                concurrency=None if concurrency == d.RECIPE_CONCURRENCY else concurrency,
                                generator=spec.generator)
            entry = d.load_entry()
            entry.check_config(config, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
            mirror_work = Path(os.environ.get(ROOT_ENV) or DEFAULT_ROOT) / "mirror-work"
            mirror_work.mkdir(parents=True, exist_ok=True)
            env = d.shard_environment(run, paths, mirror_work=mirror_work, api_key_env=None)
            write_json(root / "rollout-run.json", {
                "tasks": tasks, "image_prefix": prefix, "served_name": spec.served_name, "upstream": spec.upstream.kind,
                "generator": spec.generator, "repeats": args.repeats, "concurrency": concurrency,
                "concurrency_note": note, "config": str(config), "proxy": proxy.base_url,
                "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **generation_record(settings)})
            print(f"rollouts.py: {note}", file=sys.stderr)
            if settings != d.OFFICIAL_SETTINGS:
                print(f"rollouts.py: generation limits {settings} (the official ones are {d.OFFICIAL_SETTINGS})",
                      file=sys.stderr)
            print(f"rollouts.py: {len(tasks)} instance(s) x {args.repeats} in {root} (log: {root / 'nel.log'})",
                  file=sys.stderr, flush=True)
            started = time.monotonic()
            code = d.run_child([sys.executable, str(d.LIB / "entry.py"), "eval", "run", str(config)], env,
                               root / "nel.log", root, args.verbose, keep_fds=keep)
        finally:
            proxy.stop()
        summary = d.summarize(run, [d.Instance(i["instance_id"], i["repo"], i["version"], True, None)
                                    for i in instances])
        summary.pop("not_objective", None)
        summary.update(generation_record(settings))
        summary["note"] = ("outside SWE tasks; export resolved trials with rollouts.py export, then check the manifest "
                           "with validate-candidate and a check only submission")
        summary.update({"nel_exit": code, "seconds": round(time.monotonic() - started, 1), "concurrency": concurrency,
                        "generator": spec.generator, "costs": trial_costs(summary, load_calls(root))})
        write_json(root / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    return 0 if code == 0 and summary["trials"] else 1


def new_run_dir(out: str | None) -> Path:
    if out:
        path = Path(out).resolve()
        if path.exists() and any(path.iterdir()):
            raise RolloutError(f"--out {path} exists and is not empty")
    else:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        path = (Path(os.environ.get(ROOT_ENV) or DEFAULT_ROOT) / f"{stamp}-{secrets.token_hex(3)}").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


# export


def content_text(content) -> str:
    """A message content as one string: a string as is, the text parts of a list joined, else empty."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p if isinstance(p, str) else str(p.get("text") or "") for p in content
                       if isinstance(p, (str, dict)))
    return ""


def think_wrap(reasoning: str | None, content) -> str:
    """The assistant content as reasoning_replay (think_tags) replays it."""
    text = content_text(content)
    if isinstance(reasoning, str) and reasoning.strip():
        return f"<think>{reasoning}</think>\n{text}"
    return text


REASONING_FORMS = ("field", "inline")


def response_message(response: dict, reasoning: str = "field") -> dict:
    """The assistant message of a raw chat completion: its text as a string ``content`` and its reasoning as
    ``reasoning_content`` (empty when there is none), the fields the base chat template renders as
    ``<think>`` R ``</think>`` C; with ``reasoning`` "inline", the replay form (the reasoning in ``<think>``
    tags before the content)."""
    choices = response.get("choices") or []
    message = (choices[0] or {}).get("message") if choices and isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise RolloutError("the response has no message")
    thought = message.get("reasoning_content") or message.get("reasoning")
    thought = thought if isinstance(thought, str) else ""
    if reasoning == "inline":
        out = {"role": "assistant", "content": think_wrap(thought, message.get("content"))}
    elif reasoning == "field":
        text = content_text(message.get("content"))
        if not thought.strip() and text.startswith("<think>") and "</think>" in text:
            # a server without a reasoning parser returns the reasoning inline: split it the same way
            thought, text = text[len("<think>"):].split("</think>", 1)
        out = {"role": "assistant", "content": text, "reasoning_content": thought}
    else:
        raise RolloutError(f"reasoning form {reasoning!r} is not one of {list(REASONING_FORMS)}")
    calls = []
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict) and isinstance(call.get("function"), dict):
            calls.append({"id": call.get("id"), "type": call.get("type") or "function",
                          "function": {"name": call["function"].get("name"),
                                       "arguments": call["function"].get("arguments")}})
    if calls:
        out["tool_calls"] = calls
    return out


def _call_ids(message: dict) -> tuple:
    return tuple(c.get("id") for c in message.get("tool_calls") or [] if isinstance(c, dict) and c.get("id"))


def trajectory_row(calls: list[tuple[dict, dict, dict]], reasoning: str = "field") -> tuple[dict, list[dict]]:
    """(sample, used calls) of one session: ``calls`` are (record, request,
    response) of its successful calls in order. The last request's messages
    with each assistant message replaced by the raw response that produced
    it (matched by tool call ids, else in order), then the last response."""
    last_record, last_request, _last_response = calls[-1]
    responses = [(record, response_message(response, reasoning)) for record, _request, response in calls]
    earlier = responses[:-1]
    by_ids = {}
    for number, (_record, message) in enumerate(earlier):
        if _call_ids(message):
            by_ids[_call_ids(message)] = number
    messages, used, following = [], [], 0
    for message in last_request.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            messages.append(message)
            continue
        number = by_ids.get(_call_ids(message)) if _call_ids(message) else None
        if number is None:
            if following >= len(earlier):
                raise RolloutError("an assistant message of the last request has no recorded response")
            number = following
        messages.append(earlier[number][1])
        used.append(earlier[number][0])
        following = number + 1
    messages.append(responses[-1][1])
    used.append(last_record)
    return {"messages": messages, "tools": last_request.get("tools") or []}, used


def instruction_template(policy) -> dict | None:
    for template in policy.data["prompt_templates"]:
        if template["path"].endswith(INSTRUCTION_TEMPLATE):
            return {k: template[k] for k in ("repository", "commit", "path", "sha256")}
    return None


def copy_code(directory: Path) -> list[dict]:
    """This tool's code under the research tree, cited with its sha256."""
    directory.mkdir(parents=True, exist_ok=True)
    out = []
    for path in (Path(__file__).resolve(), GRADER):
        data = path.read_bytes()
        target = directory / f"{sha256_bytes(data)[:12]}-{path.name}"
        if not target.is_file():
            target.write_bytes(data)
        out.append({"path": str(target), "sha256": sha256_bytes(data)})
    return out


def first_request_text(root: Path, record: dict) -> str:
    """The system and user texts of a recorded request (the instruction of the trial's task)."""
    request = json.loads(read_kept(root, record["request"]))
    return "\n".join(content_text(m.get("content")) for m in request.get("messages") or []
                     if isinstance(m, dict) and m.get("role") in ("system", "user"))


def session_instance(text: str, instances: dict[str, dict]) -> str | None:
    """The one instance whose instruction a session's first request carries (exactly, else with whitespace
    normalized), or None when none or several match."""
    found = [iid for iid, instance in instances.items() if instruction_text(instance).strip() in text]
    if len(found) != 1:
        flat = " ".join(text.split())
        found = [iid for iid, instance in instances.items() if " ".join(instance["problem_statement"].split()) in flat]
    return found[0] if len(found) == 1 else None


def salvaged_trials(root: Path, instances: dict[str, dict], by_sid: dict[str, list[dict]],
                    known: set[str]) -> list[dict]:
    """The graded trials of NeMo Evaluator's ``verified_log.jsonl`` (written as each trial is graded) whose
    session ``summary.json`` does not list: a run still going, killed or stopped early. Each one's instance is
    found by its statement in the session's first recorded request (the log names only a problem index)."""
    out = []
    for path in sorted(root.glob("nel/*/verified_log.jsonl")):
        for row in dev_tool()._read_jsonl(path):
            sid = ((row.get("scoring_details") or {}).get("d153") or {}).get("session")
            if not isinstance(sid, str) or not sid or sid in known:
                continue
            try:
                reward = float(row.get("reward"))
            except (TypeError, ValueError):
                continue
            known.add(sid)
            trial = {"instance_id": None, "repeat": row.get("repeat"), "reward": reward, "session": sid,
                     "salvaged_from": str(path.relative_to(root))}
            records = sorted(by_sid.get(sid, []), key=lambda r: r["seq"])
            if reward >= 1.0 and records:
                with contextlib.suppress(ValueError, KeyError, OSError):
                    trial["instance_id"] = session_instance(first_request_text(root, records[0]), instances)
            out.append(trial)
    return out


def run_trials(root: Path, instances: dict[str, dict], by_sid: dict[str, list[dict]]) -> tuple[list[dict], dict]:
    """(trials, state) of a run directory: the results of its ``summary.json`` when it has one, then the
    graded trials only ``verified_log.jsonl`` lists. ``state`` says whether the run finished, is live (its
    ``run.lock`` held) and how many trials were salvaged."""
    summary_path = root / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    trials = list(summary.get("results") or [])
    salvaged = salvaged_trials(root, instances, by_sid, {t.get("session") for t in trials if t.get("session")})
    lock = root / dev_tool().RUN_LOCK
    state = {"run": str(root), "finished": summary_path.is_file(),
             "live": lock.is_file() and dev_tool().lock_held(lock), "salvaged": len(salvaged)}
    return trials + salvaged, state


def self_hosted_outputs(root: Path, records: list[dict], research: Path) -> tuple[list[dict], list[str]]:
    """(outputs entries, texts) of a self hosted teacher trial: every raw response of its calls copied byte for
    byte to ``research/teacher_selfhosted/<run>/<seq>.json`` and cited with its sha256."""
    module = integrity()
    directory = research / SELF_HOSTED_DIR / root.name
    outs, texts = [], []
    for record in records:
        body = read_kept(root, record["response"])
        digest = sha256_bytes(body)
        if record.get("response_sha256") not in (None, digest):
            raise RolloutError(f"the kept response of call {record['seq']} differs from its recorded sha256")
        path = directory / f"{record['seq']:07d}.json"
        if path.is_file():
            if path.read_bytes() != body:
                raise RolloutError(f"{path} exists with other bytes (two runs named {root.name}?)")
        else:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        outs.append({"path": str(path), "sha256": digest})
        texts += module.response_texts(json.loads(body))
    return outs, texts


def export_run(root: Path, *, policy, screens, samples: Path, code: list[dict], max_per_instance: int,
               per_instance: dict[str, int], research: Path | None = None,
               reasoning: str = "field") -> tuple[list[dict], list[dict], dict]:
    """(manifest lines, rejections, state) of one run directory, finished or not."""
    module = integrity()
    research = Path(research or RESEARCH)
    run = json.loads((root / "rollout-run.json").read_text(encoding="utf-8"))
    generator = run["generator"]
    instances = {i["instance_id"]: i for i in read_jsonl(root / "instances.jsonl")}
    by_sid: dict[str, list[dict]] = {}
    for record in load_calls(root):
        if record.get("status") == 200 and record.get("sid"):
            by_sid.setdefault(record["sid"], []).append(record)
    trials, state = run_trials(root, instances, by_sid)
    template = instruction_template(policy)
    lines, rejected = [], []
    for trial in trials:
        iid = trial.get("instance_id")
        where = {"run": str(root), "instance_id": iid, "repeat": trial.get("repeat"), "session": trial.get("session")}
        if not (isinstance(trial.get("reward"), (int, float)) and trial["reward"] >= 1.0):
            continue
        try:
            if iid is None and trial.get("salvaged_from"):
                raise RolloutError("the salvaged trial's first request matches no single instance of the run")
            instance = instances.get(iid)
            if instance is None:
                raise RolloutError("the trial's instance is not in the run's instances.jsonl")
            if not instance.get("source"):
                raise RolloutError("the instance carries no source entry (import it with --receipt)")
            if max_per_instance and per_instance.get(iid, 0) >= max_per_instance:
                raise RolloutError(f"already {max_per_instance} trajectories of this instance")
            records = sorted(by_sid.get(trial.get("session") or "", []), key=lambda r: r["seq"])
            if not records:
                raise RolloutError("no recorded call of this trial's session")
            calls = [(r, json.loads(read_kept(root, r["request"])), json.loads(read_kept(root, r["response"])))
                     for r in records]
            sample, used = trajectory_row(calls, reasoning)
            sample["metadata"] = {"task": "outside_swe", "instance": iid, "dataset": instance["source"]["dataset"],
                                  "resolved": True}
            text = "\n".join(module.strings(sample))
            reasons = screens.reasons(sample, text, native=False)
            if reasons:
                raise RolloutError("refused by the screens: " + ",".join(sorted(set(reasons))))
            entry = {"kind": generator["kind"], "code": code}
            produced = module.assistant_texts(sample)
            if generator["kind"] == "teacher" and generator.get("route", "api") == "self_hosted":
                outs, outputs = self_hosted_outputs(root, records, research)
                if not produced or not module.contained(produced, outputs):
                    raise RolloutError("an assistant text is not contained in the raw outputs of the self hosted "
                                       "teacher")
                entry.update({"teacher": generator["teacher"], "route": "self_hosted", "model": generator["model"],
                              "seed": int(generator["seed"]), "outputs": outs})
            elif generator["kind"] == "teacher":
                receipts = [r.get("receipt_id") for r in records]
                if not all(receipts):
                    raise RolloutError("a call of this trial has no teacher receipt")
                outputs = []
                for rid in receipts:
                    outputs += module.response_texts(json.loads((research / "teacher" / f"{rid}.json").read_bytes()))
                if not produced or not module.contained(produced, outputs):
                    raise RolloutError("an assistant text is not contained in the raw teacher responses")
                entry.update({"teacher": generator["teacher"], "route": "api",
                              "calls": [{"receipt_id": rid} for rid in dict.fromkeys(receipts)]})
            else:
                entry.update({"checkpoint": generator["checkpoint"], "seed": int(generator["seed"])})
            if template:
                entry["prompt_template"] = template
            if instance.get("task_generators"):
                entry["task_generators"] = list(instance["task_generators"])
            data = json.dumps(sample, ensure_ascii=False, sort_keys=True).encode("utf-8")
            if len(data) > SAMPLE_MAX:
                raise RolloutError(f"the sample has {len(data)} bytes, more than the Judge's 16 MiB")
        except (RolloutError, ValueError, KeyError, OSError) as error:
            rejected.append({**where, "reason": str(error)})
            continue
        digest = sha256_bytes(data)
        path = samples / f"{iid}-{digest[:16]}.json"
        samples.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        per_instance[iid] = per_instance.get(iid, 0) + 1
        how = ("one resolved OpenHands trajectory on the task row, assembled by rollouts.py export from the "
               "scaffold's last request and the raw responses of the trial's calls")
        if trial.get("salvaged_from"):
            how += (f" (the trial's grade read from NeMo Evaluator's {trial['salvaged_from']} of a run that had not "
                    "finished)")
        lines.append({"format": 2, "sample": str(path), "sample_sha256": digest, "sources": [instance["source"]],
                      "transformations": [how], "generator": entry})
    return lines, rejected, state


def cmd_export(args) -> int:
    policy = load_policy()
    screens = integrity().Screens(policy)
    research = Path(args.research or RESEARCH)
    samples = Path(args.samples) if args.samples else research / "rollouts" / "samples"
    code = copy_code(research / "rollouts" / "code")
    reasoning = getattr(args, "reasoning", None) or "field"
    lines, rejected, states, per_instance = [], [], [], {}
    for run in args.runs:
        root = Path(run)
        for name in ("rollout-run.json", "instances.jsonl"):
            if not (root / name).is_file():
                raise RolloutError(f"{root} has no {name}; give the directory of a rollouts.py run")
        more, bad, state = export_run(root, policy=policy, screens=screens, samples=samples, code=code,
                                      max_per_instance=args.max_per_instance, per_instance=per_instance,
                                      research=research, reasoning=reasoning)
        lines += more
        rejected += bad
        states.append(state)
    manifest = Path(args.manifest) if args.manifest else research / "rollouts" / "manifest.jsonl"
    write_jsonl(manifest, lines)
    write_jsonl(manifest.with_name(manifest.name + ".rejected.jsonl"), rejected)
    print(json.dumps({"rows": len(lines), "rejected": len(rejected), "manifest": str(manifest),
                      "samples": str(samples), "reasoning": reasoning,
                      "runs": [s for s in states if s["live"] or s["salvaged"] or not s["finished"]]},
                     sort_keys=True))
    for state in states:
        if state["live"]:
            print(f"rollouts.py: {state['run']} is still running: its trials graded so far are exported; export "
                  "it again when it ends for the rest", file=sys.stderr)
    print("rollouts.py: append these lines to /workspace/candidate/training-data.jsonl, then run validate-candidate "
          "--json and a check only submission (the protected n-gram screen runs only there)", file=sys.stderr)
    return 0 if lines else 1


# CLI


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rollouts.py", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="task rows to instance records")
    imp.add_argument("file")
    imp.add_argument("--source", required=True, choices=sorted(ADAPTERS))
    imp.add_argument("--receipt", help="the file receipt id of FILE (egress.py fetch)")
    imp.add_argument("--out", required=True)
    imp.add_argument("--limit", type=int)
    imp.add_argument("--task-generator", action="append", metavar="NAME",
                     help="a model that wrote the task side of these rows (decision 33; repeatable)")
    res = sub.add_parser("resolve", help="image pins through the image gate")
    res.add_argument("instances", help="INSTANCES of import, or with --source the dataset file itself")
    res.add_argument("--source", choices=sorted(ADAPTERS),
                     help="read a dataset file through this adapter and write a pins file (operator, outside Work)")
    res.add_argument("--out", required=True)
    res.add_argument("--registry", help="https://HOST[/KEY] (default: $D153_IMAGE_GATE)")
    res.add_argument("--pins", help=f"a pins file resolved elsewhere (default: {OPERATOR_PINS} when present)")
    run = sub.add_parser("run", help="OpenHands rollouts with the evaluator's scaffold")
    run.add_argument("instances")
    run.add_argument("--teacher", choices=sorted(TEACHERS))
    run.add_argument("--route", choices=ROUTES, default="api",
                     help="api: the gateway's teacher route (default); self_hosted: the teacher's staged weights "
                          "served by you at --model-url")
    run.add_argument("--model-url")
    run.add_argument("--model-name")
    run.add_argument("--api-key-env", metavar="VAR")
    run.add_argument("--checkpoint-kind", choices=SELF_CHECKPOINT_KINDS)
    run.add_argument("--checkpoint-sha256")
    run.add_argument("--instance", action="append", metavar="ID")
    run.add_argument("--limit", type=int)
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--concurrency", type=int)
    run.add_argument("--max-tokens", type=int, help="max_tokens of every model call (default: the route's or the "
                                                    "server's)")
    run.add_argument("--retries", type=int, default=DEFAULT_RETRIES,
                     help="retries of a teacher call refused with 429, 500, 502 to 504 or 520 to 524, or cut off in "
                          f"transport (default {DEFAULT_RETRIES}; waits of {BACKOFF_START:g} s "
                          f"doubling to at most {BACKOFF_CAP:g} s, jittered)")
    run.add_argument("--seed", type=int)
    run.add_argument("--max-iterations", type=int, metavar="N",
                     help="OpenHands iterations per trial for generation (default: the official 200)")
    run.add_argument("--run-timeout", type=int, metavar="S",
                     help="agent seconds per trial for generation (default: the official 10800)")
    run.add_argument("--cmd-timeout", type=int, metavar="S",
                     help="seconds per command for generation (default: the official 1800)")
    run.add_argument("--out")
    run.add_argument("--layers-dir", help=argparse.SUPPRESS)
    run.add_argument("--mirror-dir", help=argparse.SUPPRESS)
    run.add_argument("--verbose", action="store_true")
    keep = sub.add_parser("keep", help="outside SWE tasks as candidate environments (outside_pin)")
    keep.add_argument("instances", help="RESOLVED: instances with their pins (or pinned by the operator's file)")
    keep.add_argument("--rows", required=True, help="the .rows.jsonl that import --receipt wrote beside INSTANCES")
    keep.add_argument("--instance", action="append", metavar="ID")
    keep.add_argument("--research", help=argparse.SUPPRESS)
    exp = sub.add_parser("export", help="resolved trials to SFT rows and manifest lines")
    exp.add_argument("runs", nargs="+")
    exp.add_argument("--samples")
    exp.add_argument("--manifest")
    exp.add_argument("--research", help=argparse.SUPPRESS)
    exp.add_argument("--max-per-instance", type=int, default=0)
    exp.add_argument("--reasoning", choices=REASONING_FORMS, default="field",
                     help="field: reasoning_content beside a string content (default, what the chat template "
                          "renders); inline: <think> tags in the content (the scaffold's replay form)")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    try:
        if args.command == "import":
            return cmd_import(args)
        if args.command == "resolve":
            return cmd_resolve(args)
        if args.command == "run":
            return cmd_run(args, argv)
        if args.command == "keep":
            return cmd_keep(args)
        return cmd_export(args)
    except (RolloutError, dev_error()) as error:
        print(f"rollouts.py: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
