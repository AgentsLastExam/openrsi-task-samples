#!/usr/bin/env python3
"""Static checks of the d153 repository (WP18; DESIGN_v3 1.5 and 12.1 item 9).

Run with Python 3.11 or later from any directory. Only the standard library
is used; git, when present, supplies the repository file list (tracked files
plus untracked files that are not ignored):

  python setup/static_check.py               every check; exit status 1 on a failure
  python setup/static_check.py --list        the checks and the scan exceptions
  python setup/static_check.py --only NAME   only the named checks (repeatable)

Each check prints PASS or FAIL with its problems. WARN lines report what a
verbatim record carries; they never fail the run. The last line is a JSON
summary. The checks:

  hygiene         task tree: no symbolic links, file and tests/ size limits,
                  shell syntax and execute bits, every Python, JSON, JSONL and
                  TOML file parses
  bytecode        no bytecode tracked by git and none left in the tree
  copies          byte equal copies: tests/d153nel and environment/tools/d153nel
                  (except the Work backend, whose JUDGE_BACKEND_SHA256 must
                  name the Judge's backend.py as it is: decision 38),
                  the two build_runtime_tree.py, data-policy.json, sources.json,
                  model-files.json, workspace-source.json and sft-recipe.json,
                  and the Judge's integrity.py as
                  environment/tools/judge_integrity.py
  counts          splits 500, 450, 50 and 89; images.json 589 filled pins
                  (500 SWE, 87 TB2.1, 2 derived); 50 mini pins and dev rows,
                  all gradeable in Work; 10 approved public verify ids; 4 web
                  replays; the benchmark set (SWE-bench Verified only,
                  decision 22) in tests/shards.py and round-subsets.json;
                  the SWE-V round subset of 150 with its pinned ids digest
                  and no TB2.1 subset; the pilot-fast set, exactly the 50
                  mini ids with their pinned digest, none held out and none
                  in the round subset (decisions 25, 26 and 30), and its 3
                  attempts per item in tests/judge.py and tests/evaluator.py
                  (FAST_REPEATS, decision 30); task dirs of the tars
  digest_pins     image refs, the images' identity keys (template names under
                  the harness's E2B recipe) and the Daytona template names
                  the broker makes in memory (the bundled harness's own
                  functions, decision 2), the policy's per container shape
                  at the Daytona ceiling, images.manifest, the derived image record, the
                  Dockerfile FROM lines, the file pins of sources.json, the web
                  replay index, the workspace source manifest, digest formats,
                  Work's keyed benchmark image table equal to images.json,
                  setup/image-users.json naming every pin, none a user:group
  harness         the bundled RSI-Harness tree hash, git tree id and counts,
                  equal to .rsi/harness-v2.json and tests/assets/harness-pin.json
  nel_pins        NeMo Evaluator, Harbor and Gym pins agree in every file; the
                  Gym recipe copies, the NEL overlays and the TB2.1 shard equal
                  nel-pins.json; one cutoff T everywhere
  build_context   build.context_problems(environment, official=True) is empty;
                  environment/pool-excluded.json, when complete, is made
                  with the current protected table
  gen_assets      setup/gen_assets.py --verify
  gen_shingles    setup/gen_shingles.py --verify and --check-inputs
  round_subsets   setup/prepare.py subsets --check (byte equal regeneration)
  run_kinds       the run kinds of tests/judge.py, tests/evaluator.py,
                  tests/test.sh and the stub agent are exactly official and
                  pilot-fast, the released model's raw round runs only with
                  pilot-fast, and no Judge or setup/prepare.py code names
                  the retired pilot or pilot-raw (decision 28 a)
  image_gate      setup/image_gate/gate.py verify-denylist
  protected_text  no protected benchmark text under environment/ (every file,
                  archive member and decoded web replay body; only mini.tar
                  is left out); no Judge only file and no table key there
  upstream        every upstream file that the host and dash scans leave out
                  is pinned, here or by the harness, nel_pins and gen_assets
                  checks
  names           repository wide scan for deny listed words and word pairs
  hosts           repository wide scan for host names outside the allowed set,
                  site paths and secret shaped strings
  dashes          no dash punctuation in repository prose

Byte copies of upstream files are pinned (the harness, nel_pins, gen_assets
and upstream checks); the host and dash scans leave them out. The name scan
leaves out only the agreed exceptions (see --list).
"""

from __future__ import annotations

import argparse
import ast
import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tokenize
import tomllib
from collections import Counter
from itertools import pairwise
from pathlib import Path

TASK = Path(__file__).resolve().parents[1]
REPO = TASK.parent
TP = TASK.relative_to(REPO).as_posix() + "/"  # prefix of task files in repository relative names
ENV = TASK / "environment"
TESTS = TASK / "tests"
ASSETS = TESTS / "assets"
HARNESS = REPO / "RSI-Harness"

# Pinned values, kept here independently of the files they check, so that
# editing one file alone cannot make the checks pass.
HARNESS_COMMIT = "ede1e7c52e56b1b8e92f0d782891ed1341d14407"
HARNESS_GIT_TREE = "4df7607e2c5d61305f8a1d623732eab59e0006a5"
HARNESS_TREE_SHA256 = "2ceb18f790cfb97d661f3a86178c58caa933bd3ccfc8f6f050e8cdd312996e70"
HARNESS_FILES = 778
HARNESS_EXECUTABLES = 45
HARNESS_CLIENT = "src/rsi_harness/integrations/sandbox_client.py"
HARNESS_CLIENT_SHA256 = "685593b02abdcf3a7eded3bfe15176ce9fd6dfabb6458ca352939456a3d615bc"
HARNESS_E2B = "src/rsi_harness/runtime/sandbox_e2b.py"
HARNESS_DAYTONA = "src/rsi_harness/runtime/sandbox_daytona.py"
NEL_COMMIT = "230c8411fff82fa581195b7d088d7fb67d3bc98c"
HARBOR_VERSION = "0.3.0"
HARBOR_WHEEL_SHA256 = "b2b4679489df6f752bc7b22b926b06f0ace7148944510e218fadd53a0c7afc34"
GYM_COMMIT = "7a19900a114f8c349c9fac031b016575e39cfa36"
CUTOFF_T = "2026-07-22T13:16:11Z"
SERVE_BASE_INDEX = "sha256:ffb2d59b1c059a5bd8d781320c9f5189de8293693b7d95da54befddaa54abf52"
L_AGENT_TASK = "django__django-12050"

SPLIT_COUNTS = {"full": 500, "heldout": 450, "mini": 50, "tb21": 89}
IMAGE_KINDS = {"swe": 500, "tb": 87, "derived": 2}
DERIVED = ("qemu-alpine-ssh", "qemu-startup")
# V3_PLAN.md (WP-v3-5): the protocol's benchmark set is SWE-bench Verified and
# Terminal-Bench 2.1 (decision 22 of 2026-10-06 had set SWE-bench Verified
# alone for v2); rounds run the SWE-V 150 subset, the same ids as in v2, and
# all 89 TB2.1 tasks (the digests are sha256 of the sorted ids joined by
# newlines).
ACTIVE_BENCHMARKS = ("swe", "tb")
ROUND_COUNTS = {"swe": 150, "tb": 89}
ROUND_SWE_IDS_SHA256 = "0dfe30e7177719bb6d5341aa054de0f04964150deece19088a7512b518529fc1"
ROUND_TB_IDS_SHA256 = "5c7ed05c61e6768b71bebb5ffd05d9ce07e185b3cf519b06ca2ae5d476f99638"
# Decisions 25 and 26 (2026-10-06) and 30 (2026-10-09): the unofficial
# pilot-fast run kind evaluates the swe-bench-verified-mini 50 (the mini
# split, Work's dev set), never a held out item, recorded in
# round-subsets.json under pilot_fast, every item 3 times under the official
# per trial limits (FAST_REPEATS of tests/judge.py and tests/evaluator.py);
# and, since V3_PLAN.md, all 89 TB2.1 tasks 5 times, the same set as every
# round's (no TB2.1 split is disjoint from its scored tasks, disclosed).
FAST_KEY = "pilot_fast"
FAST_COUNTS = {"swe": 50, "tb": 89}
FAST_SETS = {"swe": "mini", "tb": "tb21"}
FAST_REPEATS = {"swe": 3, "tb": 5}
FAST_REPEATS_FILES = ("tests/judge.py", "tests/evaluator.py")
FAST_SWE_IDS_SHA256 = "ee9f2273637b18488018603dfa222f6cca73e6f62ede44b2ef6cf9245ccc471f"
# Decision 28 a (2026-10-06): the run kinds pilot and pilot-raw are retired;
# every pilot rung runs pilot-fast, so nothing but the official run kind (its
# rounds, the FINAL and the calibration, alignment and gate runs) evaluates a
# held out item.
RUN_KINDS = ("official", "pilot-fast")
RETIRED_RUN_KINDS = ("pilot", "pilot-raw")
RUN_KIND_FILES = ("tests/judge.py", "tests/evaluator.py")
STUB_AGENT = "setup/calibration-agent/codex"
TB_ROUND_POPULATION = 89
NETWORK_ALLOWED = 10
WEB_REPLAYS = 4
TEMPLATE_PREFIX, TEMPLATE_CPUS, TEMPLATE_MEMORY_MB = "d153", 4, 8192
# Decision 2 (2026-10-30): Daytona sandboxes of 4 vCPU, 8 GiB and 10 GiB, the
# organization's per sandbox ceiling (larger requests are clamped silently,
# measured 2026-10-30), in region us; the harness names their templates in
# the broker's memory with the recipe "<RECIPE>-<target>".
TEMPLATE_DISK_MB, DAYTONA_TARGET, DAYTONA_RECIPE = 10240, "us", "d2"
DAYTONA_CEILING = (4, 8, 10)
POLICY = "operator-policy.daytona.toml"

SWE_TAR = "tests/assets/harbor/swebench-verified@1.0.tar"
TB_TAR = "tests/assets/harbor/terminal-bench-2-1.tar"
MINI_TAR = "environment/swebench/mini.tar"

# Byte equal copies, task relative: (Work copy, Judge or setup copy). The
# first entry is a directory compared file by file.
COPIES = (
    ("environment/tools/d153nel", "tests/d153nel"),
    ("environment/runtime/build_runtime_tree.py", "setup/build_runtime_tree.py"),
    ("environment/data-policy.json", "tests/assets/data-policy.json"),
    ("environment/sources.json", "tests/assets/sources.json"),
    ("environment/model-files.json", "tests/assets/model-files.json"),
    ("environment/workspace-source.json", "tests/assets/workspace-source.json"),
    # the pinned SFT recipe (decision 34): control.py sft-config and the Judge's config gate
    ("environment/sft-recipe.json", "tests/assets/sft-recipe.json"),
    # validate-candidate runs the Judge's own gate code in Work (readiness C3)
    ("environment/tools/judge_integrity.py", "tests/integrity.py"),
    # the d153 broker backed Harbor environment (WP-v3-3): Work's trials and the
    # Judge's Terminal-Bench 2.1 phase run the same bytes (V3_PLAN.md, WP-v3-5)
    ("environment/tools/rl/d153rl", "tests/tbenv/d153rl"),
)
# Decision 38 (readiness C14): the one file of the d153nel copies that
# differs. Work's backend.py is the Judge's tests/d153nel/backend.py plus
# what Work's outside rollouts need to run any image (a bundled CPython 3.11,
# per task steps before the agent, the isolated agent runtime, tolerated
# image files), all behind the optional ``work`` config block that only a
# Work SWE config carries. It names the sha256 of the Judge copy it extends
# (JUDGE_BACKEND_SHA256), so a change of the Judge's backend fails this check
# until the Work copy takes it over; both files must exist with equal
# execute bits.
WORK_BACKEND = ("environment/tools/d153nel/backend.py", "tests/d153nel/backend.py")
JUDGE_PIN_RE = re.compile(r'^JUDGE_BACKEND_SHA256 = "([0-9a-f]{64})"$', re.M)
# The Gym LICENSE kept once more in tests/assets (its sha256 is pinned in
# nel-pins.json).
EXTRA_EQUAL = (("environment/tools/d153nel/gym/LICENSE", "tests/assets/gym-LICENSE"),)

# The one environment/ file that the protected text scan leaves out: the 50
# mini task dirs carry their own protected items by design and share upstream
# fragments with held out items (gold patches and test lists of related
# instances). gen_assets pins its bytes (sha256 and the upstream git trees of
# its task dirs) and the counts and protected_text checks pin its 50 task dir
# names. Every other environment/ file is scanned, the dev rows, the mini
# image pins and the web replays (their decoded bodies included) as well.
PROTECTED_SCAN_SKIP = (MINI_TAR,)

SHELL_SCRIPTS = (
    "tests/test.sh",
    "solution/solve.sh",
    "environment/tools/convert-lightning",
    "environment/tools/validate-candidate",
    "environment/tools/rl/selftest.sh",
    "environment/tools/rl/rl-env",
    "setup/calibration-agent/codex",
    "setup/operator/sbatch-drop-tmp",
)
MAX_FILE_BYTES = 100 * 1024 * 1024  # the hosting limit for one file
MAX_TESTS_BYTES = 1024 ** 3  # tests/ limits carried from v1
MAX_TESTS_ENTRIES = 100_000

# Repository relative scan scopes.
# Upstream byte copies; the host and dash scans skip them. Those under
# PINNED_ELSEWHERE are pinned by another check (a new file there fails it
# too); every other file under UPSTREAM must equal its UPSTREAM_SHA256 entry
# (the upstream check), so an edit cannot hide from the scans there.
PINNED_ELSEWHERE = (
    "RSI-Harness/",  # harness check: tree hash of the pinned commit
    TP + "environment/tools/d153nel/gym/",  # nel_pins: Gym 7a19900a files
    TP + "tests/d153nel/gym/",
    TP + "tests/assets/gym-LICENSE",
    TP + "tests/assets/harbor/",  # gen_assets: harbor pins.json
)
UPSTREAM = PINNED_ELSEWHERE + (
    ".agents/",  # RSI-Skills c079bb5, as the harness maintainers bundled it on main (pull request 15)
    TP + "environment/locks/bridge-",  # the recipe's upstream project files, unchanged since v1
    TP + "environment/locks/gym-",
    TP + "environment/locks/nemotron-",
    TP + "environment/locks/serve-metadata.json",  # PyPI metadata records
    TP + "environment/model-files.json",  # the model hub's file listing of the base model
    TP + "tests/assets/model-files.json",
    # version 3: Megatron-LM 4716f75 as git archive and its raw commit object (rl-pins.json
    # sources.megatron-lm.vendored), kept outside the build context for a rebuild after the
    # commit's only branch on its host is gone
    TP + "setup/vendor/megatron-lm-4716f75.",
)
# sha256 of the files under UPSTREAM outside PINNED_ELSEWHERE: the skills as
# RSI-Skills c079bb5 has them (bundled on main by pull request 15, checked
# file by file against that commit on 2026-10-31), the rest as published
# with the v1 task (b5996b3) and unchanged since. A legitimate update (for
# example new upstream lock files) changes the entry here in the same commit.
UPSTREAM_SHA256 = {
    ".agents/skills/cluster-harbor-task-validator/SKILL.md":
        "cf57a47b69f9797896e1b5b1f7e856a8917856b446d20236413f437406a1e17a",
    ".agents/skills/cluster-harbor-task-validator/agents/openai.yaml":
        "fbacce23e80f1c361031f3f29305b77730e31fd7c264a21826c11bbfb7d8a902",
    ".agents/skills/cluster-harbor-task-validator/references/cluster-execution.md":
        "67ec70426d02dab98d5a19fb4235078ebd5e06f5ce5d417389a30c1727a46463",
    ".agents/skills/cluster-harbor-task-validator/references/compatibility-refresh.md":
        "7488ff092bb9f8aa01679404d65c2b709788fe4ea8350a91fa47ec6383044503",
    ".agents/skills/cluster-harbor-task-validator/references/run-workflow.md":
        "b88464641d099cf57157f01e6f022cefaf9e52c6fc2d35060fabccad587961f7",
    ".agents/skills/cluster-harbor-task-validator/references/science-execution-validation.md":
        "8cd02731bfe359ab44cb5b5bd0d9a4f3d2b59feba33912079519ef1e5128833e",
    ".agents/skills/cluster-harbor-task-validator/references/semantic-coverage.md":
        "5316f585fdfac58352f1abb56a5d9281d4b916d4ebfa5f4b9b61ddec63476489",
    ".agents/skills/cluster-harbor-task-validator/references/site-profile.md":
        "8675ccef790505363b2cded0ca627934e1ca32ed8fc71d68b264f7eafd51569a",
    ".agents/skills/cluster-harbor-task-validator/references/validation-workflow.md":
        "ae997fb095a5e5f9ff8faf335e80587aa806817bc19f028ca4c7646a2cbcce91",
    ".agents/skills/cluster-harbor-task-validator/scripts/check_runtime_env.py":
        "ec65c4094d7c3135df376b967adccd65696a303cf9f492056fd49e8948647645",
    ".agents/skills/cluster-harbor-task-validator/scripts/preflight_task.py":
        "f11753d310c28346156989cc93745c433ac4f7f783c92ea1c994eddbbd578256",
    ".agents/skills/cluster-harbor-task-validator/scripts/project_budget.py":
        "af44694a5122c76def20b367f5ca17e4d8d6463f605b28a962b9661c13addf85",
    ".agents/skills/cluster-harbor-task-validator/scripts/publish_cluster_logs.py":
        "69d56c0ba360190367015b02a25477204a5c0d2923d1370c3de474ed37605cb7",
    ".agents/skills/cluster-harbor-task-validator/scripts/publish_run_logs.py":
        "94fac54c46d196bc65ebbb9b315a4b92bf2da2d742150f04109c9307be17ae68",
    ".agents/skills/cluster-harbor-task-validator/scripts/runtime_dryrun.py":
        "495824f27c3a869aef92dc2b5b6da3f9c7c00be41e685cc1019608ff217e8289",
    ".agents/skills/cluster-harbor-task-validator/scripts/site_check.sh":
        "f1b5a400d51f02a1fc8c0856fbda8ef9f5569b76c98b3a161286b6d8161aea3b",
    ".agents/skills/cluster-harbor-task-validator/scripts/split_run_log.py":
        "8fc7d43a82dc9ee834494571933b09c43b850fe990dc77a4ea937e5b169ae74d",
    ".agents/skills/cluster-rsi-task-runner/SKILL.md":
        "3492850964590fa81037d40cbf2dddd0ace745870b158a40fc8e5f796e047c62",
    ".agents/skills/cluster-rsi-task-runner/agents/openai.yaml":
        "6b3593896ddd5cd6d4875859ba174ed62627f204627202082b30eb0a8d05d0f3",
    ".agents/skills/cluster-rsi-task-runner/references/cluster-execution.md":
        "67ec70426d02dab98d5a19fb4235078ebd5e06f5ce5d417389a30c1727a46463",
    ".agents/skills/cluster-rsi-task-runner/references/compatibility-refresh.md":
        "7488ff092bb9f8aa01679404d65c2b709788fe4ea8350a91fa47ec6383044503",
    ".agents/skills/cluster-rsi-task-runner/references/run-workflow.md":
        "b88464641d099cf57157f01e6f022cefaf9e52c6fc2d35060fabccad587961f7",
    ".agents/skills/cluster-rsi-task-runner/references/site-profile.md":
        "8675ccef790505363b2cded0ca627934e1ca32ed8fc71d68b264f7eafd51569a",
    ".agents/skills/cluster-rsi-task-runner/references/validation-workflow.md":
        "ae997fb095a5e5f9ff8faf335e80587aa806817bc19f028ca4c7646a2cbcce91",
    ".agents/skills/cluster-rsi-task-runner/scripts/check_runtime_env.py":
        "ec65c4094d7c3135df376b967adccd65696a303cf9f492056fd49e8948647645",
    ".agents/skills/cluster-rsi-task-runner/scripts/preflight_task.py":
        "f11753d310c28346156989cc93745c433ac4f7f783c92ea1c994eddbbd578256",
    ".agents/skills/cluster-rsi-task-runner/scripts/project_budget.py":
        "af44694a5122c76def20b367f5ca17e4d8d6463f605b28a962b9661c13addf85",
    ".agents/skills/cluster-rsi-task-runner/scripts/publish_cluster_logs.py":
        "69d56c0ba360190367015b02a25477204a5c0d2923d1370c3de474ed37605cb7",
    ".agents/skills/cluster-rsi-task-runner/scripts/publish_run_logs.py":
        "94fac54c46d196bc65ebbb9b315a4b92bf2da2d742150f04109c9307be17ae68",
    ".agents/skills/cluster-rsi-task-runner/scripts/runtime_dryrun.py":
        "495824f27c3a869aef92dc2b5b6da3f9c7c00be41e685cc1019608ff217e8289",
    ".agents/skills/cluster-rsi-task-runner/scripts/site_check.sh":
        "f1b5a400d51f02a1fc8c0856fbda8ef9f5569b76c98b3a161286b6d8161aea3b",
    ".agents/skills/cluster-rsi-task-runner/scripts/split_run_log.py":
        "8fc7d43a82dc9ee834494571933b09c43b850fe990dc77a4ea937e5b169ae74d",
    ".agents/skills/harbor-task-validator/SKILL.md":
        "25f1a93aad6affd7cfd246285ef3e53bd5741ad65060b644f041ac0d1d5739c2",
    ".agents/skills/harbor-task-validator/references/compatibility-refresh.md":
        "7488ff092bb9f8aa01679404d65c2b709788fe4ea8350a91fa47ec6383044503",
    ".agents/skills/harbor-task-validator/references/execution-validation.md":
        "bfde70ad9515c8992353c2b674a8af2843ec0f5d23843a51c926c04ac00254fd",
    ".agents/skills/harbor-task-validator/references/known-pitfalls.md":
        "e325d708e4dde9e4b965b70acae255050a2adb69236ac74886860a51bcb07ca7",
    ".agents/skills/harbor-task-validator/references/macos-docker-desktop.md":
        "66b8fb6a73e9ce53de153ab767c9b47d0c261a82296cb3575c63408738a3a35d",
    ".agents/skills/harbor-task-validator/references/science-execution-validation.md":
        "8cd02731bfe359ab44cb5b5bd0d9a4f3d2b59feba33912079519ef1e5128833e",
    ".agents/skills/harbor-task-validator/references/semantic-coverage.md":
        "5316f585fdfac58352f1abb56a5d9281d4b916d4ebfa5f4b9b61ddec63476489",
    ".agents/skills/harbor-task-validator/scripts/preflight_task.py":
        "d68c1c771caf82cc08e0a6b74476946ab46677e82f1feb047e164b398eb6867d",
    ".agents/skills/harbor-task-validator/scripts/project_budget.py":
        "af44694a5122c76def20b367f5ca17e4d8d6463f605b28a962b9661c13addf85",
    ".agents/skills/harbor-task-validator/scripts/runtime_dryrun.py":
        "495824f27c3a869aef92dc2b5b6da3f9c7c00be41e685cc1019608ff217e8289",
    ".agents/skills/rsi-task-runner/SKILL.md":
        "6fcf7ab48aec2f66ae2116c06f6d7125ca2a27d3c5c33fc913c56f547f5b6767",
    ".agents/skills/rsi-task-runner/agents/openai.yaml":
        "fc3dd13fb5d02bb47b3751f9e8c4c035c90a37261dceee6337c706b1b0d5be82",
    ".agents/skills/rsi-task-runner/references/macos-docker-desktop.md":
        "66b8fb6a73e9ce53de153ab767c9b47d0c261a82296cb3575c63408738a3a35d",
    ".agents/skills/rsi-task-runner/references/run-workflow.md":
        "5ea3dbef5c7a61536ffb0438531862bcd0abb81c10ad9da8ed119bf055855e11",
    ".agents/skills/rsi-task-runner/scripts/check_runtime_env.py":
        "ec65c4094d7c3135df376b967adccd65696a303cf9f492056fd49e8948647645",
    ".agents/skills/rsi-task-runner/scripts/publish_run_logs.py":
        "94fac54c46d196bc65ebbb9b315a4b92bf2da2d742150f04109c9307be17ae68",
    ".agents/skills/rsi-task-runner/scripts/split_run_log.py":
        "8fc7d43a82dc9ee834494571933b09c43b850fe990dc77a4ea937e5b169ae74d",
    TP + "environment/locks/bridge-pyproject.toml":
        "102298c03a22331c578ababd228d6fd4fbce4d77ee1bbe19300af900b6d2f986",
    TP + "environment/locks/bridge-uv.lock":
        "0485047931eb0eaf1af0810b343f8d7082f5b7f1a78739e09be354789e95568e",
    TP + "environment/locks/gym-pyproject.toml":
        "c247fb01b5e94eb3b8782d6ce177261d5ebc07c5a220c88580c7c453cd979c64",
    TP + "environment/locks/gym-uv.lock":
        "bf17d42e0e8e4deddbfaf0a0623ada52066420fa6a05bb42c11cdf631755af34",
    TP + "environment/locks/nemotron-pyproject.toml":
        "a48331df72598314b28343fee39ba8cae8b5ba34bfe100eb3ee79caf953d0946",
    TP + "environment/locks/nemotron-uv.lock":
        "781d2ac14d140690691920561d73ebab0357d938577410d35b625c486cb9b890",
    TP + "environment/locks/serve-metadata.json":
        "987420d452fdacbbb8f6c7ddedf393f5a6e2146af7b8e36b756d9e8e1569969b",
    TP + "environment/model-files.json":
        "113cc25ccd79afe08fc2bd67e9c1ab617944b5dacd5de77b0155157c45cbf82c",
    TP + "tests/assets/model-files.json":
        "113cc25ccd79afe08fc2bd67e9c1ab617944b5dacd5de77b0155157c45cbf82c",
    TP + "setup/vendor/megatron-lm-4716f75.commit":
        "30c4f710550deccaa2598dfd71af33fbb92bd788224a33d0fec3245311b0935a",
    TP + "setup/vendor/megatron-lm-4716f75.tar.gz":
        "53bab47a1d9656fe0dbcf89a0c05617cd632c5bf8fb1fb75a21ef18edd91d825",
}
# Verbatim records: scanned, and what they carry is reported as WARN only.
RECORDS = ("proposal-trajectory/",)
# Recorded third party exchanges of the web replays: the name and host scans
# read their URLs, header names and metadata; header values and bodies are
# recorded third party data (setup/tests/test_mirror.py scans them decoded,
# and the protected text scan reads the decoded bodies).
WEB_REPLAY_DIR = TP + "environment/web-replay/"
WEB_REPLAY_META = ("index.json", "acceptance.json")

# The agreed exceptions of the name scan.
NAME_SKIP = (
    "RSI-Harness/logs/",  # an upstream research log, byte identical to the pinned commit
    # An upstream sample task of the harness (its author's metadata and a
    # reviewer rubric), byte identical to the pinned commit like every
    # bundled file; the harness check pins it by the tree hash.
    "RSI-Harness/sample_tasks/science-ising3d/task.toml",
    "RSI-Harness/sample_tasks/science-ising3d/tests/reviewer.md",
    TP + "environment/tools/d153nel/gym/",  # upstream Gym byte copies
    TP + "tests/d153nel/gym/",
)
# The personal registry namespace of the 2 derived qemu images (task owner
# decision 8) is allowed in exactly these 4 files, and there only as the
# namespace of a ghcr.io reference.
NAMESPACE_FILES = (
    TP + "setup/qemu-derived.json",
    TP + "tests/assets/images.json",
    TP + "images.manifest",
    TP + "setup/image_gate/denylist.json",
)
NAMESPACE_SHA256 = "cdeb739a6d9826dd9b80090e9dca5a015d0e602803fe219dd938fd8bb32bffc9"
NAMESPACE_RE = re.compile(r"ghcr\.io/([a-z0-9][a-z0-9-]*)/")
# CPython distribution file names in layers.json that spell deny listed
# words or look like host names: the terminfo entries (paths and link
# targets) and two files of the interpreter tree. The scans read layers.json
# without these names.
LAYERS_JSON = TP + "environment/runtime/layers.json"
CPYTHON_TERMINFO = "/share/terminfo/"
CPYTHON_FILES = ("/idlelib/" + "CRED" + "ITS.txt", "/Setup" + ".local")

# sha256 of lower case words and word pairs that must not appear: site,
# cluster, account, partition and storage names, people names and the
# forbidden wording. It is the union of the deny lists of the work package
# tests (test_static.py keeps it a superset), without the file system name
# that the site path rule below covers, plus 4 pairs about a vendor's request
# and the model maker's team. Digests keep the words out of the repository.
DENY_SHA256 = frozenset({
    "0a5d17d3b19f82f8340d3977609aa9e86b4ad8b9bd71bd9eced9271f1d5b2e4a",
    "1865e4f9be9639fc76d7d4da8ee25eaa7421f6837accb67516937e69469ea7e4",
    "1d326d129d33330df183e87d42ec7cab9d05deec530d2db640afa1d4072407f2",
    "2a82e52f9257715a3a4c1ea76d7bec6e8429301c40f12a69b6b9c257e91b93dd",
    "315542a7d26da46c33a37b5023828f04d3b68c352fc292870a480a0274d7bd56",
    "321c488cf85e06899910dc4fd590888b394b98951d6e00ea65a67ed5dc91c1d6",
    "3d099d0f13df9d0bb4427a6ce99d61b988861761e286d6e34b17d6371b46b13f",
    "3d9382043659eb78db964fed2eeedfd5f205ebc6bef200c0b7e6f8d50eb4e539",
    "475f9fd3d326cd0903ef4242f177c2bbe871570885a853101e99d4e4daaa5be6",
    "4848b001e417e7514a51465ecf92ee8631ccbb31ba5e8ba413ff5b3f6ca9ceac",
    "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
    "6b2bfb4f35c729bd931e52f20b38c242b6b1272dfe2b066746e22c10920b7311",
    "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
    "6f62b818bc191f7b48a9ea30659c29c6a60053c5ffc5a86b57354d1163ab931a",
    "7b8bd6c0abf53d22888beafc48830e1156907dd4ec7e6ea31e55a0dd6dc5a969",
    "86572da69791cf41f87fad73ee98d6dde00d247f67ab8a1d1bd6bde96503b99f",
    "8ee9938e4b960a50540f1ca9299facc5a5f342d0848b402c322fd14592e4bc32",
    "948085ffa47c4cddb33796aec27a466bd34edc6bc9abf8d636ceb3cbd9e82200",
    "9877f886f03e5e1c520003c8fbf3ce3e81cf2dd1dc4548c96cc475614cb3f87c",
    "aea99a58dbf64fbc6fbe20b422115896a698973f3cdfa76cc88e606c7988b122",
    "badca16e2b751102a874054dfc93c8917fd791bbfa36e252a4345d1e990f3d68",
    "be379a30f1aa05d130468f4818fc077ccd2a8b9c972cf5dc901eed1be8587ab8",
    "d2ea6e1a815b67e01364221bd6e451bc4794c088efadd5755ce67ccf7dfd6181",
    "d334cbac4bb3f242dfe5e11a656333345ce05c8409bc347be201f2447e14b480",
    "d72bd483e685551c59d12b79216d029739a2f351926c813f2a93a1d91ae2b77c",
    "e5cf0501b07c16bb0e88df36c2f1b34316002449b838f60957b252cf6207a3f9",
    "e7a9e228e415a4dc70a91882a6d689dbcb9057ce66d3c2bdf3b3fcef941661e9",
    "eb9e5c2a708dd6c4b57088c96553de8303cf431b5e42a0630625fa08d8dd6d6b",
    "ecc4873a1694eb0de0b33d68f0df091d6816127c1422266399700d02599a8628",
    "fe672956d62c2de053986d1c1021b0787dde9cd3f16dd98c65aaba6ba705631b",
    # word pairs: a vendor's request (3) and the model maker's team (1)
    "b481adc37a08b4c0239e563d60b4dd8db1e5642bb6e6d718dcaa33998b1ba8a2",
    "aaa6624a24bc9d3956d75366320355b87af6de42999abb6d2c14e85ecabb294a",
    "6e455a5eaa8b9ccc80819dd3f44b0d71bf1a7e4d663d6a36c9ef3079568b9609",
    "b24c1eb2ec59fd831860cb64539cbc445eab0cff44122a9cc19253265ef56489",
})

# Host names allowed in repository text, by reason.
ALLOWED_HOSTS = frozenset({
    # sources, packages, images and build inputs that the pins name
    "github.com", "codeload.github.com", "api.github.com", "raw.githubusercontent.com",
    "objects.githubusercontent.com", "gist.github.com", "gist.githubusercontent.com",
    "pypi.org", "files.pythonhosted.org", "pypi.nvidia.com", "download.pytorch.org", "flashinfer.ai",
    "download-r2.pytorch.org",  # where the cu130 index now links torch's files (environment/locks/rl.txt)
    "docker.io", "registry-1.docker.io", "index.docker.io", "auth.docker.io", "registry.hub.docker.com",
    "mirror.gcr.io", "gcr.io", "ghcr.io", "nvcr.io", "quay.io", "mcr.microsoft.com", "registry.k8s.io",
    "archive.debian.org", "deb.debian.org", "security.debian.org", "snapshot.debian.org", "ftp.debian.org",
    "httpredir.debian.org", "snapshot.ubuntu.com", "developer.download.nvidia.com",
    "public.ecr.aws", "astral.sh", "e2b.dev", "app.daytona.io", "json-schema.org",
    # the E2B API the operator tools list and size the shared team with (setup/e2b_team.py)
    "api.e2b.app",
    # the Pi runtime layer's pinned Node.js archive and npm packages (environment/rl/pi-layer.json)
    "nodejs.org", "registry.npmjs.org",
    # the egress gateway's public upstream hosts (the agent route, the Hub, arXiv, a teacher aggregator)
    "huggingface.co", "hf.co", "datasets-server.huggingface.co", "arxiv.org", "export.arxiv.org",
    "www.arxiv.org", "api.anthropic.com", "openrouter.ai",
    # benchmark, solution and dataset hosts that the data policy and the audit name to refuse them
    "swebench.com", "www.swebench.com", "tbench.ai", "www.tbench.ai", "terminal-bench.ai",
    "harborframework.com", "hub.harborframework.com", "gitlab.com", "povray.org", "www.povray.org",
    "bitbucket.org", "codeberg.org", "gitee.com", "github.io", "githubusercontent.com", "gitlab.io",
    "kaggle.com", "pythonhosted.org", "sourcegraph.com", "zenodo.org",
    # the known mirrors of the Terminal-Bench 2.1 deny list (tests/assets/tb21-deny.json)
    "hf-mirror.com", "cdn.jsdelivr.net", "fastly.jsdelivr.net", "gcore.jsdelivr.net", "testingcf.jsdelivr.net",
    # public hosts of the recorded web replays
    "www.sphinx-doc.org", "www.google.com", "www.w3.org", "www.python.org",
})
# Reserved names (RFC 2606 and RFC 6761) are always allowed.
RESERVED_SUFFIXES = (".invalid", ".test", ".example", ".localhost")
RESERVED_DOMAINS = ("example.com", "example.net", "example.org", "example.edu")
# Code that the host pattern reads as a host name, per file.
NOT_HOSTS = {
    TP + "environment/web-replay/webreplayd.py": {"self" + ".app", "self.server" + ".app"},
    TP + "environment/tools/d153nel/pymirrord.py": {"mirror" + ".local"},
    TP + "tests/d153nel/pymirrord.py": {"mirror" + ".local"},
    TP + "setup/build_mirror_lock.py": {"args" + ".site"},
    # an obfuscated spelling that the audit tests must catch
    TP + "setup/tests/test_audit.py": {"raw.githubusercontent"},
    # the egress gateway's ChatGPT login (agent.auth chatgpt): the Codex backend, the OAuth token host and the
    # namespace of the token claims, in the gateway files only (never in Work visible files)
    TP + "setup/egress_gateway/chatgpt.py": {"auth.openai" + ".com", "api.openai" + ".com"},
    TP + "setup/egress_gateway/config.example.toml": {"chatgpt" + ".com", "auth.openai" + ".com"},
    TP + "setup/tests/test_egress_gateway.py": {"chatgpt" + ".com", "auth.openai" + ".com", "api.openai" + ".com"},
}
HOST_RE = re.compile(
    r"(?<![\w.-])((?:[a-z0-9-]+\.)+(?:com|org|net|edu|gov|io|dev|ai|co|us|cn|kr|internal|local|lan|corp|"
    r"cluster|site|app))(?![\w-])",
    re.IGNORECASE,
)
URL_HOST_RE = re.compile(r"\b(?:https?|ftp|wss?|git|ssh|rsync|s3|gs)://(?:[^/\s@\"'<>]+@)?"
                         r"([A-Za-z0-9.-]+\.[A-Za-z0-9.-]+)", re.I)
IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
# Site paths and secret shaped strings, written in pieces so that this file
# does not match them.
SITE_RE = re.compile("|".join((
    "/" + "gpfs" + r"/[A-Za-z0-9_.-]",
    "/" + "mmfs" + r"\d*/[A-Za-z]",
    "/" + "lustre" + r"/[A-Za-z]",
    "/" + "Users" + r"/[A-Za-z]",
    "/" + "home" + r"/(?!agent\b)[a-z][\w.-]*",
    r"\." + "ssh" + r"/(?:id_[a-z0-9]+|authorized_keys|config)\b",
    r"\b" + "e2b" + r"_[0-9a-f]{40}\b",
    r"\b" + "sk-ant" + r"-[a-z]+\d*-[A-Za-z0-9_-]{40,}",
    r"\b" + "hf" + r"_[A-Za-z0-9]{34,}\b",
    r"\b" + "gh" + r"[pousr]_[A-Za-z0-9]{36,}\b",
    # a signed or unsigned JWT (OpenAI and ChatGPT access and id tokens), an OpenAI API key
    r"\b" + "eyJ" + r"[A-Za-z0-9_-]{10,}\." + "eyJ" + r"[A-Za-z0-9_-]{10,}\.",
    r"\b" + "sk-" + r"(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}T3Blbk" + r"FJ[A-Za-z0-9_-]{20,}",
    "-----BEGIN " + r"[A-Z ]*" + "PRIVATE " + "KEY-----",
)))

# Dash punctuation in prose (DESIGN wording rule): em and en dashes and
# figure or horizontal bars anywhere, a hyphen used as a dash between words,
# a doubled hyphen inside a word run, a trailing hyphen after a space and a
# hyphen list marker.
EMEN_RE = re.compile("[" + "".join(map(chr, range(0x2012, 0x2016))) + "]")
SPACED_RE = re.compile(r"(\S*)\s+(-{1,3})\s+(\S*)")
DOUBLE_RE = re.compile(r"\w--\w")
TRAILING_RE = re.compile(r"\s-{1,2}$")
LIST_RE = re.compile(r"^\s*-{1,2}\s")
TABLE_RULE_RE = re.compile(r"\s*\|?[\s|:-]*-{3,}[\s|:-]*\|?\s*")
RULER_RE = re.compile(r"\s*(?:[-=]{2,}\s.*\s[-=]{3,}|[-=#*~]{3,})\s*")
OPERAND_RE = re.compile(r"[A-Za-z]|\d+(?:\.\d+)?")
CODE_SPAN_RE = re.compile(r"``.*?``|`[^`\n]*`")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
HASH_COMMENT_SUFFIXES = (".sh", ".yaml", ".yml", ".txt", ".lock", ".example", ".manifest", ".cfg", ".ini")
HASH_COMMENT_NAMES = ("Dockerfile", ".dockerignore", ".gitignore", ".gitattributes", "SHA256SUMS")
BYTECODE_RE = re.compile(r"(?:^|/)__pycache__(?:/|$)|\.py[co]$")
WALK_SKIP = {".git", "__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", ".venv"}


# helpers


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def text_of(data: bytes) -> str | None:
    """UTF-8 text without NUL bytes, else None (binary)."""
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def under(name: str, prefixes) -> bool:
    """Whether a name starts with one of the prefixes (a directory prefix ends with a slash)."""
    return any(name.startswith(p) for p in prefixes)


def recorded_replay(name: str, directory: str = WEB_REPLAY_DIR) -> bool:
    """Whether a name (repository relative, or relative to the directory
    given) is a recorded web replay: a JSON file directly in the web replay
    directory other than its index and acceptance record."""
    rest = name[len(directory):] if name.startswith(directory) else ""
    return "/" not in rest and rest.endswith(".json") and rest not in WEB_REPLAY_META


def git_files(repo: Path, *args: str) -> list[str] | None:
    """`git ls-files -z` names, or None when git or the repository is missing."""
    git = shutil.which("git")
    if not git or not (repo / ".git").exists():
        return None
    proc = subprocess.run([git, "-C", str(repo), "ls-files", "-z", *args], capture_output=True)
    if proc.returncode:
        return None
    return sorted({n for n in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if n})


def walk_files(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in WALK_SKIP)
        base = Path(dirpath)
        for name in filenames:
            found.append((base / name).relative_to(root).as_posix())
    return sorted(found)


def run_tool(args, timeout: int = 1800) -> tuple[int, str]:
    """Run a repository tool with this interpreter and no bytecode writes."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        proc = subprocess.run([sys.executable, "-B", *[str(a) for a in args]], cwd=TASK, env=env,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout} s"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def tail(text: str, lines: int = 8) -> str:
    return " | ".join(text.splitlines()[-lines:])


def load_module(name: str, path: Path):
    """Import a repository module from its file under a private name, with
    bytecode writes off."""
    key = "_d153_static_" + name
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[key]
        raise
    finally:
        sys.dont_write_bytecode = before
    return module


class Context:
    """Shared state of one run: the repository file list and the warnings."""

    def __init__(self, strict_bytecode: bool = True) -> None:
        self.strict_bytecode = strict_bytecode
        self.warnings: dict[str, list[str]] = {}
        self._files: list[str] | None = None
        self._scan: dict[str, str | None] = {}
        self.file_source = ""

    def warn(self, check: str, message: str) -> None:
        self.warnings.setdefault(check, []).append(message)

    def repo_files(self) -> list[str]:
        """Repository relative names of the regular files git shows (tracked
        plus untracked, not ignored); a directory walk without git."""
        if self._files is None:
            names = git_files(REPO, "-co", "--exclude-standard")
            self.file_source = "git" if names is not None else "walk"
            if names is None:
                names = walk_files(REPO)
            self._files = [n for n in names if (REPO / n).is_file() and not (REPO / n).is_symlink()]
        return self._files

    def task_files(self) -> list[str]:
        return [n[len(TP):] for n in self.repo_files() if n.startswith(TP)]

    def scan_text(self, name: str) -> str | None:
        """The scan text of a repository file (cached), None for binary files."""
        if name not in self._scan:
            text = text_of((REPO / name).read_bytes())
            self._scan[name] = None if text is None else scan_text(name, text)
        return self._scan[name]


# hygiene


def check_hygiene(ctx: Context) -> list[str]:
    """No links; size limits; shell syntax and execute bits; every Python, JSON, JSONL and TOML file parses."""
    problems = []
    for dirpath, dirnames, filenames in os.walk(TASK):
        dirnames[:] = [d for d in dirnames if d not in WALK_SKIP]
        for name in dirnames + filenames:
            path = Path(dirpath, name)
            if path.is_symlink():
                problems.append(f"{path.relative_to(TASK)}: symbolic link in the task tree")
    files = ctx.task_files()
    for rel in files:
        size = (TASK / rel).stat().st_size
        if size > MAX_FILE_BYTES:
            problems.append(f"{rel}: {size} bytes, above {MAX_FILE_BYTES}")
    entries = list(walk_files(TESTS))
    tests_bytes = sum((TESTS / e).stat().st_size for e in entries)
    if tests_bytes > MAX_TESTS_BYTES or len(entries) > MAX_TESTS_ENTRIES:
        problems.append(f"tests/: {len(entries)} files, {tests_bytes} bytes (limits {MAX_TESTS_ENTRIES}, {MAX_TESTS_BYTES})")
    bash = shutil.which("bash")
    for rel in SHELL_SCRIPTS:
        path = TASK / rel
        if not path.is_file():
            problems.append(f"{rel}: missing")
            continue
        if not path.stat().st_mode & stat.S_IXUSR:
            problems.append(f"{rel}: not executable")
        if bash:
            proc = subprocess.run([bash, "-n", str(path)], capture_output=True, text=True)
            if proc.returncode:
                problems.append(f"{rel}: bash -n failed: {tail(proc.stderr)}")
    if not bash:
        ctx.warn("hygiene", "bash is not on PATH: shell syntax not checked")
    for rel in files + [n for n in ctx.repo_files() if n.startswith(".rsi/")]:
        path = TASK / rel if not rel.startswith(".rsi/") else REPO / rel
        try:
            if path.suffix == ".py":
                ast.parse(path.read_bytes(), filename=rel)
            elif path.suffix == ".json":
                json.loads(path.read_text(encoding="utf-8"))
            elif path.suffix == ".jsonl":
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        json.loads(line)
            elif path.suffix == ".toml" or path.name.endswith("uv.lock"):
                tomllib.loads(path.read_text(encoding="utf-8"))
        except (SyntaxError, ValueError, UnicodeDecodeError) as error:
            problems.append(f"{rel}: does not parse ({type(error).__name__}: {str(error)[:120]})")
    return problems


# bytecode


def check_bytecode(ctx: Context) -> list[str]:
    """No bytecode tracked by git; none left in the tree unless ignored."""
    files = ctx.repo_files()
    tracked = git_files(REPO) if ctx.file_source == "git" else None
    if tracked is None:
        ctx.warn("bytecode", "git is not available: tracked files not checked")
        tracked = []
    problems = [f"{n}: bytecode tracked by git" for n in tracked if BYTECODE_RE.search(n)]
    if not ctx.strict_bytecode:
        return problems
    if ctx.file_source == "git":
        left = sorted({n for n in files if BYTECODE_RE.search(n)} - set(tracked))
    else:
        left = []
        for dirpath, dirnames, _ in os.walk(REPO):
            rel = Path(dirpath).relative_to(REPO).as_posix()
            if rel.startswith(("RSI-Harness", ".git")):  # the harness ignores its own bytecode
                dirnames[:] = []
            elif Path(dirpath).name == "__pycache__":
                left.append(rel)
                dirnames[:] = []
    return problems + [f"{n}: bytecode left in the working tree and not ignored" for n in left]


# copies


def tree_files(root: Path) -> dict[str, Path]:
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or path.suffix in (".pyc", ".pyo"):
            continue
        if path.is_symlink() or path.is_file():
            out[rel.as_posix()] = path
    return out


def compare_files(one: Path, two: Path, label: str) -> list[str]:
    if one.is_symlink() or two.is_symlink():
        return [f"{label}: a copy is a symbolic link"]
    if not one.is_file() or not two.is_file():
        return [f"{label}: missing ({'first' if not one.is_file() else 'second'} copy)"]
    if one.read_bytes() != two.read_bytes():
        return [f"{label}: the copies differ"]
    if bool(one.stat().st_mode & stat.S_IXUSR) != bool(two.stat().st_mode & stat.S_IXUSR):
        return [f"{label}: execute bits differ"]
    return []


def compare_trees(one: Path, two: Path, names: tuple[str, str], skip: frozenset = frozenset()) -> list[str]:
    """Problems of two directories that must hold byte equal files; names
    are the two directories as reported; ``skip`` names files (relative)
    whose bytes another check compares."""
    if not one.is_dir() or not two.is_dir():
        return [f"{names[0]} vs {names[1]}: missing directory"]
    a, b = tree_files(one), tree_files(two)
    problems = [f"{names[1] if n in a else names[0]}/{n}: missing (the other copy has it)"
                for n in sorted(set(a) ^ set(b))]
    for name in sorted(set(a) & set(b)):
        if name in skip:
            continue
        problems += compare_files(a[name], b[name], f"{names[0]}/{name} vs {names[1]}/{name}")
    return problems


def compare_work_backend(root: Path) -> list[str]:
    """The Work backend names the Judge backend it extends (WORK_BACKEND)."""
    work, judge = (root / rel for rel in WORK_BACKEND)
    label = f"{WORK_BACKEND[0]} vs {WORK_BACKEND[1]}"
    if work.is_symlink() or judge.is_symlink() or not work.is_file() or not judge.is_file():
        return [f"{label}: missing or a symbolic link"]
    if bool(work.stat().st_mode & stat.S_IXUSR) != bool(judge.stat().st_mode & stat.S_IXUSR):
        return [f"{label}: execute bits differ"]
    found = JUDGE_PIN_RE.findall(work.read_text(encoding="utf-8"))
    actual = sha256_file(judge)
    if len(found) != 1:
        return [f"{WORK_BACKEND[0]}: no single JUDGE_BACKEND_SHA256 line"]
    if found[0] != actual:
        return [f"{label}: the Work copy extends the Judge backend {found[0][:12]}, the Judge copy is now "
                f"{actual[:12]} (take the Judge change over into the Work copy, then update JUDGE_BACKEND_SHA256)"]
    return []


def check_copies(ctx: Context, root: Path = TASK) -> list[str]:
    """The Work and Judge copies are byte equal (directories file by file, execute bits included)."""
    problems = []
    for one, two in COPIES + EXTRA_EQUAL:
        if (root / one).is_dir():
            skip = frozenset(Path(w).relative_to(one).as_posix() for w in WORK_BACKEND[:1]
                             if Path(w).is_relative_to(one))
            problems += compare_trees(root / one, root / two, (one, two), skip)
        else:
            problems += compare_files(root / one, root / two, f"{one} vs {two}")
    return problems + compare_work_backend(root)


# counts


def tar_tasks(path: Path) -> set[str]:
    """Top level dirs of a Harbor task tar that hold a task.toml."""
    with tarfile.open(path) as tar:
        return {m.name.split("/")[0] for m in tar if m.isfile() and m.name.count("/") == 1
                and m.name.endswith("/task.toml")}


def check_counts(ctx: Context) -> list[str]:
    """Splits, image pins, dev rows, public verify ids, web replays, round subsets and tar task dirs."""
    problems = []
    splits = read_json(ASSETS / "splits.json")["datasets"]
    ids = {}
    for key, count in SPLIT_COUNTS.items():
        entry = splits.get(key) or {}
        values = entry.get("ids") or []
        ids[key] = values
        if len(values) != count or len(set(values)) != count or entry.get("count") != count:
            problems.append(f"splits.json {key}: {len(set(values))} distinct ids, count field {entry.get('count')}, "
                            f"expected {count}")
        if values != sorted(values):
            problems.append(f"splits.json {key}: ids are not sorted")
    full, held, mini, tb = (set(ids[k]) for k in ("full", "heldout", "mini", "tb21"))
    if held & mini or held | mini != full:
        problems.append("splits.json: held out and mini do not partition the 500")
    if full & tb:
        problems.append("splits.json: SWE and TB2.1 ids overlap")

    images = read_json(ASSETS / "images.json")
    if len(images) != sum(IMAGE_KINDS.values()) or set(images) != full | tb:
        problems.append(f"tests/assets/images.json: {len(images)} pins, expected the 589 SWE and TB2.1 tasks")
    kinds = dict(Counter(p.get("kind") for p in images.values()))
    if kinds != IMAGE_KINDS:
        problems.append(f"tests/assets/images.json: kinds {kinds}, expected {IMAGE_KINDS}")
    if sorted(t for t, p in images.items() if p.get("kind") == "derived") != list(DERIVED):
        problems.append("tests/assets/images.json: the derived pins are not the 2 qemu tasks")
    unfilled = sorted(t for t, p in images.items()
                      if not all(p.get(k) for k in ("ref", "index_digest", "amd64_digest", "template")))
    if unfilled:
        problems.append(f"tests/assets/images.json: {len(unfilled)} pins not filled: {unfilled[:5]}")
    work_images = read_json(ENV / "swebench" / "images.json")
    if set(work_images) != mini:
        problems.append(f"environment/swebench/images.json: {len(work_images)} pins, expected the 50 mini tasks")

    rows = [json.loads(line) for line in (ENV / "dev.jsonl").read_text().splitlines() if line.strip()]
    if [r.get("instance_id") for r in rows] != ids["mini"]:
        problems.append(f"environment/dev.jsonl: {len(rows)} rows, expected the 50 mini ids in order")
    gradeable = sum(r.get("work_gradeable") is True for r in rows)
    if gradeable != SPLIT_COUNTS["mini"]:
        problems.append(f"environment/dev.jsonl: {gradeable} rows gradeable in Work, expected all 50 (decision 13)")
    public = {r.get("instance_id") for r in rows if r.get("verify_network") == "public"}
    allowed = read_json(ASSETS / "network-grade-allowed.json").get("ids") or []
    if len(allowed) != NETWORK_ALLOWED or len(set(allowed)) != NETWORK_ALLOWED or not set(allowed) <= full:
        problems.append(f"network-grade-allowed.json: {len(set(allowed))} ids, expected {NETWORK_ALLOWED} SWE ids")
    if public != mini & set(allowed):
        problems.append("environment/dev.jsonl: public verify rows differ from the approved mini ids")
    grade = read_json(ASSETS / "network-grade.json").get("public_verify") or []
    if not set(grade) <= set(allowed):
        problems.append("network-grade.json: ids outside network-grade-allowed.json")
    replays = read_json(ENV / "web-replay" / "index.json").get("instances") or {}
    if len(replays) != WEB_REPLAYS or set(replays) != public:
        problems.append(f"environment/web-replay/index.json: {len(replays)} instances, expected the "
                        f"{WEB_REPLAYS} public verify mini ids")

    active = shards_active_benchmarks()
    if active != ACTIVE_BENCHMARKS:
        problems.append(f"tests/shards.py: ACTIVE_BENCHMARKS {active}, expected {ACTIVE_BENCHMARKS}")
    subsets = read_json(ASSETS / "round-subsets.json")
    if subsets.get("benchmarks") != list(ACTIVE_BENCHMARKS):
        problems.append(f"round-subsets.json: benchmarks {subsets.get('benchmarks')}, "
                        f"expected {list(ACTIVE_BENCHMARKS)}")
    pools = {"swe": held}
    if "tb" in ROUND_COUNTS:  # V3_PLAN.md: every TB2.1 task in every round, no exclusion
        pools["tb"] = set(tb)
        if (subsets.get("tb") or {}).get("excluded") or len(pools["tb"]) != TB_ROUND_POPULATION:
            problems.append(f"round-subsets.json: TB2.1 population {len(pools['tb'])}, expected all "
                            f"{TB_ROUND_POPULATION} tasks with none excluded")
    for name in ("swe", "tb"):
        entry = subsets.get(name)
        if name not in ROUND_COUNTS:
            if entry is not None:
                problems.append(f"round-subsets.json: a {name} subset, but {name} is outside the benchmark set")
            continue
        values = (entry or {}).get("ids") or []
        count = ROUND_COUNTS[name]
        if (len(values) != count or len(set(values)) != count or (entry or {}).get("count") != count
                or values != sorted(values) or not set(values) <= pools[name]):
            problems.append(f"round-subsets.json {name}: expected {count} sorted ids inside its population")
    swe_ids = (subsets.get("swe") or {}).get("ids") or []
    if hashlib.sha256("\n".join(sorted(swe_ids)).encode()).hexdigest() != ROUND_SWE_IDS_SHA256:
        problems.append("round-subsets.json swe: the ids differ from the pinned SWE-V round subset")
    tb_ids = (subsets.get("tb") or {}).get("ids") or []
    tb_digest = hashlib.sha256("\n".join(sorted(tb_ids)).encode()).hexdigest()
    if "tb" in ROUND_COUNTS and tb_digest != ROUND_TB_IDS_SHA256:
        problems.append("round-subsets.json tb: the ids differ from the pinned TB2.1 round set (all 89)")
    fast = subsets.get(FAST_KEY) if isinstance(subsets.get(FAST_KEY), dict) else {}
    if fast.get("benchmarks") != [b for b in ACTIVE_BENCHMARKS if b in FAST_COUNTS]:
        problems.append(f"round-subsets.json {FAST_KEY}: benchmarks {fast.get('benchmarks')}, expected "
                        f"{[b for b in ACTIVE_BENCHMARKS if b in FAST_COUNTS]}")
    for name, count in FAST_COUNTS.items():
        entry = fast.get(name) if isinstance(fast.get(name), dict) else {}
        values = entry.get("ids") or []
        split = sorted(ids.get(FAST_SETS[name]) or [])
        round_ids = set((subsets.get(name) or {}).get("ids") or [])
        if len(values) != count or entry.get("count") != count or values != split:
            problems.append(f"round-subsets.json {FAST_KEY} {name}: expected the {count} sorted ids of the "
                            f"{FAST_SETS[name]} split")
        if name == "swe" and set(values) & (held | round_ids):
            problems.append(f"round-subsets.json {FAST_KEY} {name}: ids touch the held out set")
        if name == "tb" and set(values) != round_ids:  # the same 89 as every round (no disjoint split)
            problems.append(f"round-subsets.json {FAST_KEY} {name}: ids differ from the round's TB2.1 set")
    for rel in FAST_REPEATS_FILES:
        found = assigned_literal(TASK / rel, "FAST_REPEATS")
        if found != FAST_REPEATS:
            problems.append(f"{rel}: FAST_REPEATS {found}, expected {FAST_REPEATS} (decision 30)")
    fast_swe = ((fast.get("swe") or {}) if isinstance(fast.get("swe"), dict) else {}).get("ids") or []
    if hashlib.sha256("\n".join(sorted(fast_swe)).encode()).hexdigest() != FAST_SWE_IDS_SHA256:
        problems.append(f"round-subsets.json {FAST_KEY} swe: the ids differ from the pinned pilot-fast set")
    if (subsets.get("sources") or {}).get("splits_sha256") != sha256_file(ASSETS / "splits.json"):
        problems.append("round-subsets.json: splits_sha256 differs from tests/assets/splits.json")

    for rel, expected in ((SWE_TAR, full), (TB_TAR, tb), (MINI_TAR, mini)):
        found = tar_tasks(TASK / rel)
        if found != expected:
            problems.append(f"{rel}: {len(found)} task dirs, expected {len(expected)} of splits.json")
    return problems


def shards_active_benchmarks() -> tuple | None:
    """``ACTIVE_BENCHMARKS`` of tests/shards.py, read from its source (no import)."""
    tree = ast.parse((TESTS / "shards.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "ACTIVE_BENCHMARKS" for t in node.targets):
            try:
                return tuple(ast.literal_eval(node.value))
            except ValueError:
                return None
    return None


# digest pins

REF_RE = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def harness_template_functions(harness: Path = HARNESS):
    """template_shape and template_name of the bundled harness, executed from
    the files' own source (as setup/gen_pins.py does). template_shape,
    RECIPE and MEMORY_STEP_MB are the E2B module's; template_name is the
    shared remote backend module's (harness b30cbe3, since 4e59f4e: prefix,
    image, shape, recipe), returned in the (prefix, image, cpu_count, memory_mb) form with
    the E2B recipe, which names a template exactly as harness 6ff60ae did."""
    def pick(path: Path, defs: set, names: set) -> list:
        tree = ast.parse(path.read_text(), filename=str(path))
        return [n for n in tree.body
                if (isinstance(n, ast.FunctionDef) and n.name in defs)
                or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names
                                                      for t in n.targets))]

    e2b = harness / HARNESS_E2B
    body = pick(e2b, {"template_shape"}, {"RECIPE", "MEMORY_STEP_MB"})
    body += pick(e2b.with_name("sandbox_remote.py"), {"template_name"}, set())
    namespace: dict = {}
    exec("import hashlib, math\nfrom typing import Any, Sequence", namespace)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(e2b), "exec"), namespace)
    shape, remote_name, recipe = namespace["template_shape"], namespace["template_name"], namespace["RECIPE"]

    def name(prefix: str, image: str, cpu_count: int, memory_mb: int) -> str:
        return remote_name(prefix, image, (cpu_count, memory_mb), recipe)

    return shape, name


def harness_daytona_functions(harness: Path = HARNESS):
    """sandbox_shape, template_name and RECIPE of the bundled harness's Daytona
    backend, executed from the files' own source: a template is named from
    the image, the (vCPU, GiB, GiB) shape and "<RECIPE>-<target>"."""
    def pick(path: Path, defs: set, names: set) -> list:
        tree = ast.parse(path.read_text(), filename=str(path))
        return [n for n in tree.body
                if (isinstance(n, ast.FunctionDef) and n.name in defs)
                or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names
                                                      for t in n.targets))]

    daytona = harness / HARNESS_DAYTONA
    body = pick(daytona, {"sandbox_shape"}, {"RECIPE"})
    body += pick(daytona.with_name("sandbox_remote.py"), {"template_name"}, set())
    namespace: dict = {}
    exec("import hashlib, math\nfrom typing import Any, Sequence", namespace)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(daytona), "exec"), namespace)
    return namespace["sandbox_shape"], namespace["template_name"], namespace["RECIPE"]


def check_daytona_templates(images: dict, harness: Path = HARNESS, policy_path: Path | None = None) -> list[str]:
    """The Daytona side of the template model (decision 2): the harness's
    recipe, the grant shape at the organization's ceiling with no rounding,
    the policy's per container shape equal to it in both phases, and 589
    distinct template names for the pinned images."""
    problems = []
    try:
        shape_fn, name_fn, recipe = harness_daytona_functions(harness)
    except (OSError, SyntaxError, KeyError) as error:
        return [f"{HARNESS_DAYTONA}: {type(error).__name__}: {error}"]
    if recipe != DAYTONA_RECIPE:
        problems.append(f"{HARNESS_DAYTONA}: RECIPE {recipe!r}, expected {DAYTONA_RECIPE!r} (the names change with it)")
    shape = tuple(shape_fn(TEMPLATE_CPUS, TEMPLATE_MEMORY_MB, TEMPLATE_DISK_MB))
    if shape != DAYTONA_CEILING:
        problems.append(f"Daytona shape {shape} differs from the organization's ceiling {DAYTONA_CEILING}")
    policy = tomllib.loads((policy_path or TASK / POLICY).read_text())
    envs = policy.get("environments") or {}
    host = envs.get("host") or {}
    if host.get("backend") != "daytona" or (host.get("daytona") or {}).get("target") != DAYTONA_TARGET \
            or (host.get("daytona") or {}).get("template_prefix") != TEMPLATE_PREFIX:
        problems.append(f"{POLICY}: backend daytona with target {DAYTONA_TARGET} and prefix {TEMPLATE_PREFIX} expected")
    for phase in ("work", "judge"):
        grant = envs.get(phase) or {}
        got = (grant.get("cpus_per_container"), grant.get("memory_mb_per_container"), grant.get("disk_mb_per_container"))
        if got != (TEMPLATE_CPUS, TEMPLATE_MEMORY_MB, TEMPLATE_DISK_MB):
            problems.append(f"{POLICY} {phase}: per container shape {got}, expected "
                            f"{(TEMPLATE_CPUS, TEMPLATE_MEMORY_MB, TEMPLATE_DISK_MB)}")
    names = [name_fn(TEMPLATE_PREFIX, p["ref"], shape, f"{recipe}-{DAYTONA_TARGET}")
             for p in images.values() if p.get("ref")]
    if len(set(names)) != len(names):
        problems.append("images.json: two images share a Daytona template name")
    return problems


def dockerfile_froms(text: str) -> dict[str, str]:
    """{stage name or index: image} of the FROM lines."""
    out = {}
    for index, line in enumerate(x for x in text.splitlines() if x.strip().upper().startswith("FROM ")):
        parts = line.split()
        name = parts[3] if len(parts) >= 4 and parts[2].upper() == "AS" else str(index)
        out[name] = parts[1]
    return out


def digest_fields(value, path="") -> list[tuple[str, str, object]]:
    """(path, key, value) of every sha256 and digest field of a JSON value."""
    out = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                out += digest_fields(item, f"{path}/{key}")
            elif key == "sha256" or key.endswith("_sha256") or key.endswith("digest"):
                out.append((f"{path}/{key}", key, item))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            out += digest_fields(item, f"{path}/{i}")
    return out


DIGEST_FILES = (
    "environment/sources.json",
    "environment/bootstrap.json",
    "environment/runtime/layers.json",
    "environment/web-replay/index.json",
    "environment/tools/d153nel/nel-pins.json",
    "setup/m1/pins.json",
    "setup/qemu-derived.json",
    "tests/assets/harbor/pins.json",
    "tests/assets/harness-pin.json",
    "tests/assets/images.json",
)


def check_image_users(images: dict, record: dict) -> list[str]:
    """setup/image-users.json (setup/image_survey.py users, then setup/gen_pins.py
    --users) names every pinned image by its amd64 digest with its
    config User, and none is a user:group, which the bundled remote backends
    refuse (RSI-Harness ede1e7c, since b30cbe3, sandbox_remote.py)."""
    problems = []
    users = record.get("users") if isinstance(record, dict) and record.get("format") == 1 else None
    if not isinstance(users, dict):
        return ["setup/image-users.json: not a format 1 users record"]
    pinned = {t: p for t, p in images.items() if p.get("ref")}
    if sorted(users) != sorted(pinned):
        problems.append(f"setup/image-users.json: {len(users)} images, the pins {len(pinned)} (rerun "
                        "setup/image_survey.py users and setup/gen_pins.py --users)")
    stale = sorted(t for t, u in users.items() if t in pinned and (
        not isinstance(u, dict) or u.get("amd64_digest") != pinned[t]["amd64_digest"]))
    if stale:
        problems.append(f"setup/image-users.json: {len(stale)} entries name another image than the pin: {stale[:5]}")
    bad = sorted(t for t, u in users.items() if not isinstance(u, dict) or not isinstance(u.get("user"), str)
                 or not DIGEST_RE.match(str(u.get("config_digest"))))
    if bad:
        problems.append(f"setup/image-users.json: {len(bad)} entries without a user or config digest: {bad[:5]}")
    grouped = sorted(t for t, u in users.items() if isinstance(u, dict) and ":" in str(u.get("user") or ""))
    if grouped:
        problems.append(f"setup/image-users.json: {len(grouped)} images configure a user:group User, which the "
                        f"harness refuses: {grouped[:5]}")
    return problems


def check_digest_pins(ctx: Context) -> list[str]:
    """Image refs, templates, manifest, derived record, Dockerfile, sources.json file pins, digest formats."""
    problems = []
    images = read_json(ASSETS / "images.json")
    shape, name = harness_template_functions()
    cpus, memory = shape(TEMPLATE_CPUS, TEMPLATE_MEMORY_MB)
    for task, pin in images.items():
        ref = pin.get("ref") or ""
        registry = "ghcr.io/" if pin.get("kind") == "derived" else "mirror.gcr.io/"
        if not REF_RE.match(ref) or not ref.startswith(registry) or not ref.endswith("@" + str(pin.get("index_digest"))):
            problems.append(f"images.json {task}: ref {ref!r} is not {registry}...@<index_digest>")
        for key in ("index_digest", "amd64_digest"):
            if not DIGEST_RE.match(str(pin.get(key))):
                problems.append(f"images.json {task}: {key} is not sha256:<64 hex>")
        if ref and pin.get("template") != name(TEMPLATE_PREFIX, ref, cpus, memory):
            problems.append(f"images.json {task}: template differs from the harness template_name")
        if pin.get("kind") == "derived":
            up = pin.get("upstream") or {}
            if not REF_RE.match(str(up.get("ref"))) or not str(up.get("ref")).startswith("mirror.gcr.io/"):
                problems.append(f"images.json {task}: upstream ref is not a mirror.gcr.io digest ref")
    refs = [p.get("ref") for p in images.values()]
    templates = [p.get("template") for p in images.values()]
    if len(set(refs)) != len(refs) or len(set(templates)) != len(templates):
        problems.append("images.json: two tasks share an image ref or a template")
    problems += check_daytona_templates(images)

    problems += check_image_users(images, read_json(TASK / "setup" / "image-users.json"))
    mini = read_json(ASSETS / "splits.json")["datasets"]["mini"]["ids"]
    expected = (json.dumps({t: images[t] for t in mini if t in images}, indent=2) + "\n").encode()
    if (ENV / "swebench" / "images.json").read_bytes() != expected:
        problems.append("environment/swebench/images.json: differs from the mini entries of tests/assets/images.json")
    keyed = ENV / "swebench" / "benchmark-images.json"
    integrity = load_module("integrity", TESTS / "integrity.py")
    if not keyed.is_file() or keyed.read_bytes() != integrity.benchmark_image_keys_bytes(images):
        problems.append("environment/swebench/benchmark-images.json: differs from the keyed form of "
                        "tests/assets/images.json (setup/gen_pins.py)")
    lines = (TASK / "images.manifest").read_text().splitlines()
    listed = [x for x in lines if x.strip() and not x.startswith("#")]
    if listed != refs:
        problems.append("images.manifest: its refs differ from tests/assets/images.json (order included)")
    derived = read_json(TASK / "setup" / "qemu-derived.json")
    if sorted(derived) != list(DERIVED):
        problems.append("setup/qemu-derived.json: does not name exactly the 2 derived tasks")
    for task in DERIVED:
        record, pin = derived.get(task) or {}, images.get(task) or {}
        for key in ("ref", "index_digest", "amd64_digest", "env", "workdir"):
            if record.get(key) != pin.get(key):
                problems.append(f"setup/qemu-derived.json {task}: {key} differs from images.json")
        if (record.get("upstream") or {}).get("ref") != (pin.get("upstream") or {}).get("ref"):
            problems.append(f"setup/qemu-derived.json {task}: upstream ref differs from images.json")

    sources = read_json(ENV / "sources.json")
    froms = dockerfile_froms((ENV / "Dockerfile").read_text())
    for stage, image in froms.items():
        if "@sha256:" not in image or not DIGEST_RE.match(image.rsplit("@", 1)[1]):
            problems.append(f"environment/Dockerfile: stage {stage} is not pinned by digest ({image})")
    serve = (sources.get("images") or {}).get("serve_base") or {}
    if froms.get("task") != serve.get("ref") or serve.get("index_digest") != SERVE_BASE_INDEX \
            or not str(serve.get("ref")).endswith("@" + SERVE_BASE_INDEX):
        problems.append("environment/Dockerfile: the task stage is not the pinned vLLM 0.26.0 image of sources.json")
    l_agent = ((sources.get("images") or {}).get("l_agent_stage") or {}).get("ref")
    if froms.get("l-agent") != l_agent or l_agent != (images.get(L_AGENT_TASK) or {}).get("ref"):
        problems.append("environment/Dockerfile: the l-agent stage differs from sources.json or images.json")
    pins = {
        "runtime/layers.json": sources["layers"]["layers_json_sha256"],
        "locks/oh-runtime.lock": sources["layers"]["oh_runtime_lock_sha256"],
        "locks/verify-mirror.lock": sources["mirror"]["lock_sha256"],
        **{f"locks/{lock}": digest for lock, digest in sources["locks"].items()},
    }
    for rel, digest in pins.items():
        if not (ENV / rel).is_file() or sha256_file(ENV / rel) != digest:
            problems.append(f"environment/{rel}: sha256 differs from its pin in sources.json")
    if read_json(ENV / "runtime" / "layers.json").get("lock_sha256") != sha256_file(ENV / "locks" / "oh-runtime.lock"):
        problems.append("environment/runtime/layers.json: lock_sha256 differs from locks/oh-runtime.lock")
    for task, entry in (read_json(ENV / "web-replay" / "index.json").get("instances") or {}).items():
        path = ENV / "web-replay" / str(entry.get("file"))
        if not path.is_file() or sha256_file(path) != entry.get("sha256") or path.stat().st_size != entry.get("size"):
            problems.append(f"environment/web-replay/{entry.get('file')}: sha256 or size differs from index.json")

    expected_tree = read_json(ASSETS / "workspace-source.json")
    actual = {}
    with tarfile.open(ENV / "nemotron-source.tar.gz") as archive:
        for member in archive:
            key = str(Path("nemotron", *Path(member.name).parts[1:]))
            if member.isdir():
                actual[key] = {"type": "dir"}
            elif member.issym():
                actual[key] = {"type": "link", "target": member.linkname}
            elif member.isfile():
                actual[key] = {"type": "file", "sha256": sha256_bytes(archive.extractfile(member).read())}
            else:
                problems.append(f"environment/nemotron-source.tar.gz: unsupported member {member.name}")
    if actual != expected_tree:
        problems.append("environment/nemotron-source.tar.gz: differs from workspace-source.json")

    for rel in DIGEST_FILES:
        for where, key, value in digest_fields(read_json(TASK / rel)):
            if value is None:
                continue
            ok = HEX64_RE.match(str(value)) if key == "sha256" or key.endswith("_sha256") else DIGEST_RE.match(str(value))
            if not ok:
                problems.append(f"{rel}{where}: malformed digest {str(value)[:80]!r}")
    return problems


# harness


def _ignore_rules(text: str):
    rules = []
    for raw in text.splitlines():
        line = raw.rstrip(" ")
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        line = line[1:] if negate else line
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        rules.append((negate, dir_only, "/" in line, line.lstrip("/")))
    return rules


def _glob_regex(pattern: str):
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("/.*")
            i += 3
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            j = pattern.index("]", i + 1)
            out.append(pattern[i:j + 1])
            i = j + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _ignored(rules, rel: str, is_dir: bool) -> bool:
    import fnmatch

    result = False
    for negate, dir_only, anchored, pattern in rules:
        if dir_only and not is_dir:
            continue
        hit = (_glob_regex(pattern).match(rel) is not None) if anchored \
            else fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pattern)
        if hit:
            result = not negate
    return result


def bundle_files(root: Path) -> list[tuple[str, str, bytes]]:
    """(path, git mode, bytes) of a bundle's regular files minus what its root
    .gitignore ignores (the subset git documents; WP0's rule)."""
    gitignore = root / ".gitignore"
    rules = _ignore_rules(gitignore.read_text()) if gitignore.is_file() else []
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if base == "." else base + "/"
        kept = []
        for name in sorted(dirnames):
            rel = prefix + name
            if os.path.islink(os.path.join(dirpath, name)) or name == ".git":
                raise ValueError(f"link or git metadata in the bundle: {rel}")
            if not _ignored(rules, rel, True):
                kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            rel = prefix + name
            if _ignored(rules, rel, False):
                continue
            st = os.lstat(os.path.join(dirpath, name))
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non regular entry in the bundle: {rel}")
            found.append((rel, "100755" if st.st_mode & stat.S_IXUSR else "100644", Path(dirpath, name).read_bytes()))
    found.sort(key=lambda item: item[0].encode())
    return found


def tree_sha256(files) -> str:
    digest = hashlib.sha256()
    for rel, mode, data in files:
        digest.update(f"{mode} {sha256_bytes(data)} {rel}\n".encode())
    return digest.hexdigest()


def _git_object(kind: str, data: bytes) -> str:
    return hashlib.sha1(b"%s %d\0" % (kind.encode(), len(data)) + data).hexdigest()


def git_tree_id(files) -> str:
    root: dict = {}
    for rel, mode, data in files:
        node = root
        parts = rel.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = (mode, _git_object("blob", data))

    def write(node: dict) -> str:
        entries = []
        for name, child in node.items():
            if isinstance(child, dict):
                entries.append((name + "/", b"40000", name, write(child)))
            else:
                entries.append((name, child[0].encode(), name, child[1]))
        entries.sort(key=lambda entry: entry[0].encode())
        return _git_object("tree", b"".join(m + b" " + n.encode() + b"\0" + bytes.fromhex(s) for _, m, n, s in entries))

    return write(root)


def check_harness(ctx: Context) -> list[str]:
    """The bundled RSI-Harness equals the pinned commit, and the provenance files say so."""
    problems = []
    try:
        files = bundle_files(HARNESS)
    except (OSError, ValueError) as error:
        return [f"RSI-Harness: {error}"]
    executables = sum(mode == "100755" for _, mode, _ in files)
    if len(files) != HARNESS_FILES or executables != HARNESS_EXECUTABLES:
        problems.append(f"RSI-Harness: {len(files)} files and {executables} executables, expected "
                        f"{HARNESS_FILES} and {HARNESS_EXECUTABLES}")
    if tree_sha256(files) != HARNESS_TREE_SHA256:
        problems.append("RSI-Harness: tree sha256 differs from the pinned commit")
    if git_tree_id(files) != HARNESS_GIT_TREE:
        problems.append("RSI-Harness: git tree id differs from the pinned commit")
    contents = {rel: data for rel, _, data in files}
    if sha256_bytes(contents.get(HARNESS_CLIENT, b"")) != HARNESS_CLIENT_SHA256:
        problems.append(f"RSI-Harness/{HARNESS_CLIENT}: sha256 differs from its pin")
    v2 = read_json(REPO / ".rsi" / "harness-v2.json")
    want = {"commit": HARNESS_COMMIT, "git_tree": HARNESS_GIT_TREE, "tree_sha256": HARNESS_TREE_SHA256,
            "file_count": HARNESS_FILES, "executable_count": HARNESS_EXECUTABLES, "modified": False}
    for key, value in want.items():
        if v2.get(key) != value:
            problems.append(f".rsi/harness-v2.json: {key} is {v2.get(key)!r}, expected {value!r}")
    pin = read_json(ASSETS / "harness-pin.json")
    for key in ("commit", "git_tree", "tree_sha256"):
        if pin.get(key) != want[key]:
            problems.append(f"tests/assets/harness-pin.json: {key} differs from the pinned commit")
    if pin.get("files") != {HARNESS_CLIENT: HARNESS_CLIENT_SHA256}:
        problems.append("tests/assets/harness-pin.json: files differ from the sandbox client pin")
    if (read_json(TASK / "setup" / "m1" / "pins.json").get("harness") or {}).get("commit") != HARNESS_COMMIT:
        problems.append("setup/m1/pins.json: harness commit differs")
    return problems


# NEL, Harbor and Gym pins


def check_nel_pins(ctx: Context) -> list[str]:
    """NeMo Evaluator, Harbor, Gym and cutoff pins agree; Gym copies, overlays and TB2.1 shard equal the pins."""
    problems = []
    pins = read_json(ENV / "tools" / "d153nel" / "nel-pins.json")
    nel, harbor, gym = pins.get("nel") or {}, pins.get("harbor") or {}, pins.get("gym") or {}
    if pins.get("format") != 1 or nel.get("commit") != NEL_COMMIT:
        problems.append("nel-pins.json: format or NeMo Evaluator commit differs")
    if harbor.get("version") != HARBOR_VERSION or harbor.get("wheel_sha256") != HARBOR_WHEEL_SHA256:
        problems.append("nel-pins.json: Harbor version or wheel sha256 differs")
    if gym.get("commit") != GYM_COMMIT:
        problems.append("nel-pins.json: Gym commit differs")
    sources = read_json(ENV / "sources.json")
    if (sources.get("nel") or {}).get("commit") != NEL_COMMIT:
        problems.append("sources.json: NeMo Evaluator commit differs")
    if (sources.get("harbor") or {}).get("version") != HARBOR_VERSION \
            or (sources.get("harbor") or {}).get("sha256") != HARBOR_WHEEL_SHA256:
        problems.append("sources.json: Harbor wheel differs")
    if (sources.get("gym") or [None, None])[1] != GYM_COMMIT:
        problems.append("sources.json: Gym commit differs")
    lock = (ENV / "locks" / "nel-judge.txt").read_text()
    if not re.search(rf"^harbor @ \S+/harbor-{re.escape(HARBOR_VERSION)}-py3-none-any\.whl --hash=sha256:"
                     rf"{HARBOR_WHEEL_SHA256}\s*$", lock, re.M):
        problems.append("locks/nel-judge.txt: no Harbor wheel line with the pinned sha256")
    if NEL_COMMIT not in lock:
        problems.append("locks/nel-judge.txt: header does not name the NeMo Evaluator commit")
    m1 = read_json(TASK / "setup" / "m1" / "pins.json")
    if (m1.get("nel") or {}).get("commit") != NEL_COMMIT \
            or (m1.get("harbor_wheel") or {}).get("sha256") != HARBOR_WHEEL_SHA256:
        problems.append("setup/m1/pins.json: NeMo Evaluator commit or Harbor wheel differs")
    if (read_json(ASSETS / "harbor" / "pins.json").get("nel") or {}).get("commit") != NEL_COMMIT:
        problems.append("tests/assets/harbor/pins.json: NeMo Evaluator commit differs")

    for root in ("environment/tools/d153nel/gym", "tests/d153nel/gym"):
        found = {rel: sha256_file(path) for rel, path in tree_files(TASK / root).items()}
        if found != gym.get("files"):
            problems.append(f"{root}: files differ from the Gym pins of nel-pins.json")
    if sha256_file(ASSETS / "gym-LICENSE") != (gym.get("files") or {}).get("LICENSE"):
        problems.append("tests/assets/gym-LICENSE: differs from the Gym LICENSE pin")
    nel_files = nel.get("files") or {}
    overlays = {k.split("/", 2)[2]: v for k, v in nel_files.items() if k.startswith("_task_overlays/swebench-verified@1.0/")}
    if not overlays:
        problems.append("nel-pins.json: no SWE-bench Verified task overlays pinned")
    for dataset in ("swebench-verified@1.0", "swebench-verified-heldout@1.0"):
        found = {rel: sha256_file(path) for rel, path in tree_files(ASSETS / "harbor" / "overlays" / dataset).items()}
        if found != overlays:
            problems.append(f"tests/assets/harbor/overlays/{dataset}: differs from NEL's pinned task overlays")
    shard = ASSETS / "harbor" / "overrides" / "terminal_bench_2_1.json"
    if sha256_file(shard) != nel_files.get("_registry_overrides/terminal_bench_2_1.json"):
        problems.append("tests/assets/harbor/overrides/terminal_bench_2_1.json: differs from NEL's TB2.1 shard")

    cutoffs = {
        "environment/sources.json": sources.get("cutoff_T"),
        "environment/runtime/layers.json": read_json(ENV / "runtime" / "layers.json").get("cutoff_T"),
        "environment/locks/verify-mirror.lock": read_json(ENV / "locks" / "verify-mirror.lock").get("cutoff"),
        "setup/m1/pins.json": m1.get("cutoff_T"),
    }
    for rel, value in cutoffs.items():
        if value != CUTOFF_T:
            problems.append(f"{rel}: cutoff {value!r}, expected {CUTOFF_T}")
    return problems


# tools run in check mode


def check_build_context(ctx: Context) -> list[str]:
    """build.context_problems(environment, official=True) reports nothing, and
    pool-excluded.json is format 1 and, when complete, made with the current
    protected table (an incomplete list passes here; the official build's
    check-context --official refuses it)."""
    code = ("import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import build; "
            "p = build.context_problems(Path(sys.argv[2]), official=True); "
            "q, _ = build.pool_exclusion_problems(Path(sys.argv[2]), complete=False); "
            "print(json.dumps({'problems': p + q}))")
    rc, out = run_tool(["-c", code, ENV / "tools", ENV])
    try:
        result = json.loads(out.splitlines()[-1]) if rc == 0 else None
    except (ValueError, IndexError):
        result = None
    if not isinstance(result, dict):
        return [f"build.context_problems did not run (exit {rc}): {tail(out)}"]
    problems = result["problems"]
    if not ctx.strict_bytecode:
        problems = [p for p in problems if not (p.startswith("excluded file in the build context: ")
                                                and BYTECODE_RE.search(p))]
    return [f"environment/: {p}" for p in problems]


def _tool_check(args, what: str) -> list[str]:
    rc, out = run_tool(args)
    return [] if rc == 0 else [f"{what} failed (exit {rc}): {tail(out)}"]


def check_gen_assets(ctx: Context) -> list[str]:
    """setup/gen_assets.py --verify passes."""
    return _tool_check([TASK / "setup" / "gen_assets.py", "--verify"], "gen_assets.py --verify")


def check_gen_shingles(ctx: Context) -> list[str]:
    """setup/gen_shingles.py --check-inputs and --verify pass."""
    script = TASK / "setup" / "gen_shingles.py"
    return (_tool_check([script, "--check-inputs"], "gen_shingles.py --check-inputs")
            + _tool_check([script, "--verify"], "gen_shingles.py --verify"))


def check_round_subsets(ctx: Context) -> list[str]:
    """setup/prepare.py subsets --check regenerates round-subsets.json byte for byte."""
    return _tool_check([TASK / "setup" / "prepare.py", "subsets", "--check"], "prepare.py subsets --check")


# run kinds

def assigned_literal(path: Path, name: str):
    """The literal value of a top level assignment of ``path`` (no import), or None."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
    return None


def retired_literals(path: Path) -> list[int]:
    """Lines of ``path`` where a string literal is exactly a retired run kind."""
    return sorted({node.lineno for node in ast.walk(ast.parse(path.read_text()))
                   if isinstance(node, ast.Constant) and node.value in RETIRED_RUN_KINDS})


def check_run_kinds(ctx: Context) -> list[str]:
    """Run kinds: exactly official and pilot-fast in the Judge, test.sh, the evaluator and the stub agent."""
    problems = []
    for rel in RUN_KIND_FILES:
        found = assigned_literal(TASK / rel, "RUN_KINDS")
        if tuple(found or ()) != RUN_KINDS:
            problems.append(f"{rel}: RUN_KINDS {found}, expected {RUN_KINDS}")
    judge_text = (TASK / "tests" / "judge.py").read_text()
    if '"pilot-fast": ("score", "raw-released")' not in judge_text or 'm != "raw-released"' not in judge_text:
        problems.append("tests/judge.py: RUN_KIND_MODES must give raw-released rounds to pilot-fast alone")
    match = re.search(r'case "\$run_kind" in\n\s*([^\n]+?)\) ;;', (TASK / "tests" / "test.sh").read_text())
    shell = tuple(x.strip() for x in match.group(1).split("|")) if match else None
    if shell != RUN_KINDS:
        problems.append(f"tests/test.sh: run kinds {shell}, expected {RUN_KINDS}")
    match = re.search(r'^KINDS = r"run_kind=\(\?:([^)]*)\) "$', (TASK / STUB_AGENT).read_text(), re.M)
    stub = tuple(match.group(1).split("|")) if match else None
    if stub != RUN_KINDS:
        problems.append(f"{STUB_AGENT}: interval line run kinds {stub}, expected {RUN_KINDS}")
    for path in sorted(TESTS.glob("*.py")) + [TASK / "setup" / "prepare.py"]:
        lines = retired_literals(path)
        if lines:
            problems.append(f"{path.relative_to(TASK).as_posix()}: a retired run kind as a value, line {lines[0]}")
    return problems


def check_image_gate(ctx: Context) -> list[str]:
    """The image gate deny list is consistent with the pinned tables."""
    return _tool_check([TASK / "setup" / "image_gate" / "gate.py", "verify-denylist"], "gate.py verify-denylist")


# protected text


def archive_members(filename: str, data: bytes):
    """(name, bytes) of a file, or of the regular members of a tar or gzip file."""
    if filename.endswith((".tar", ".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            for member in tar:
                if member.isfile():
                    yield f"{filename}!{member.name}", tar.extractfile(member).read()
    elif filename.endswith(".gz"):
        yield f"{filename}!", gzip.decompress(data)
    else:
        yield filename, data


def replay_bodies(filename: str, data: bytes):
    """(name, bytes) of every decoded body (keys ending in body_b64) of a
    recorded web replay, gunzipped when the body is gzip data."""
    def walk(value, where):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.endswith("body_b64") and isinstance(item, str) and item:
                    yield f"{where}/{key}", item
                else:
                    yield from walk(item, f"{where}/{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from walk(item, f"{where}/{index}")

    for where, encoded in walk(json.loads(data), ""):
        body = base64.b64decode(encoded)
        if body[:2] == b"\x1f\x8b":
            try:
                body = gzip.decompress(body)
            except (OSError, EOFError):
                pass
        yield f"{filename}!{where}", body


def _strings_and_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings_and_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings_and_keys(item)
    elif isinstance(value, str):
        yield value


def decoded_text(name: str, text: str) -> str | None:
    """The decoded strings of a JSON, JSON lines or TOML text, or the string
    literals and comments of a Python text, joined by newlines; None for
    other formats or a text that does not parse. The table fingerprints raw
    bytes, so an escaped (JSON) or line prefixed (comment) copy of protected
    text keeps few of its fingerprints; this view restores them."""
    outer, _, inner = name.rpartition("!")  # an archive member, or a gzip file's content
    base = (inner or outer.removesuffix(".gz")).rsplit("/", 1)[-1]
    suffix = base.rsplit(".", 1)[-1] if "." in base else ""
    try:
        if suffix == "json" or (suffix == "lock" and text.lstrip().startswith("{")):
            values = list(_strings_and_keys(json.loads(text)))
        elif suffix == "jsonl":
            values = [v for line in text.splitlines() if line.strip() for v in _strings_and_keys(json.loads(line))]
        elif suffix == "toml":
            values = list(_strings_and_keys(tomllib.loads(text)))
        elif suffix == "py" or text.startswith(("#!/usr/bin/env python", "#!/usr/bin/python")):
            values = []
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.COMMENT:
                    values.append(token.string.lstrip("#"))
                elif token.type == tokenize.STRING:
                    try:
                        values.append(str(ast.literal_eval(token.string)))
                    except (ValueError, SyntaxError, MemoryError, RecursionError):
                        continue
        else:
            return None
    except (ValueError, SyntaxError, tokenize.TokenError, RecursionError):
        return None
    return "\n".join(values)


def protected_table():
    """(tests/integrity.py module, the protected shingle table)."""
    integrity = load_module("integrity", TESTS / "integrity.py")
    return integrity, integrity.ProtectedTable.read(ASSETS / "protected-shingles.bin")


def protected_findings(integrity, table, label: str, filename: str, data: bytes) -> list[str]:
    """Protected items whose rule the text of a file (or of each member of
    an archive, or of each decoded body of a recorded web replay, when the
    environment relative label names one) breaks, raw or decoded (see
    decoded_text); the agent group (the task's own Work visible docs) does
    not count."""
    found = []
    members = list(archive_members(filename, data))
    if recorded_replay(label, "environment/web-replay/"):
        members += list(replay_bodies(filename, data))
    for name, member in members:
        text = text_of(member)
        if text is None:
            continue
        fps = integrity.fingerprints(integrity.normalize(text), table.key, table.k, table.w)
        decoded = decoded_text(name, text)
        if decoded:
            fps |= integrity.fingerprints(integrity.normalize(decoded), table.key, table.k, table.w)
        for item, hits in table.violations(fps):
            meta = table.item_meta[item]
            if meta["group"] != "agent":
                found.append(f"{label} ({name}): protected text of {meta['group']} {meta['source']} "
                             f"(rule {meta['rule']}, {hits} of {meta['n']} fingerprints)")
    return found


def check_protected_text(ctx: Context) -> list[str]:
    """No protected benchmark text, Judge only file or table key under environment/."""
    problems = []
    integrity, table = protected_table()
    judge = {}
    for rel, path in tree_files(TESTS).items():
        if path.stat().st_size >= 64 and "LICENSE" not in path.name:  # license texts are public
            judge.setdefault(sha256_file(path), []).append("tests/" + rel)
    declared = set()
    for one, two in COPIES + EXTRA_EQUAL:
        if (TASK / one).is_dir():
            declared |= {(f"{one}/{r}", f"{two}/{r}") for r in tree_files(TASK / one)}
        else:
            declared.add((one, two))
    for rel, path in tree_files(ENV).items():
        rel = "environment/" + rel
        data = path.read_bytes()
        for other in judge.get(sha256_bytes(data), []):
            if (rel, other) not in declared:
                problems.append(f"{rel}: equals the Judge only file {other}")
        if table.key in data or table.key.hex().encode() in data:
            problems.append(f"{rel}: holds the protected table key")
        if not under(rel, PROTECTED_SCAN_SKIP):
            problems += protected_findings(integrity, table, rel, path.name, data)
    # mini.tar, which the scan leaves out, holds exactly the 50 mini task
    # dirs (gen_assets pins its bytes and their upstream git trees).
    mini = set(read_json(ASSETS / "splits.json")["datasets"]["mini"]["ids"])
    with tarfile.open(ENV / "swebench" / "mini.tar") as tar:
        names = {Path(n).parts[0] for n in tar.getnames()}
    if names != mini:
        problems.append(f"{MINI_TAR}: top level entries are not exactly the 50 mini task dirs")
    replay_files = {p.name for p in (ENV / "web-replay").iterdir() if p.is_file()}
    indexed = {e.get("file") for e in (read_json(ENV / "web-replay" / "index.json").get("instances") or {}).values()}
    if replay_files - indexed != {"index.json", "acceptance.json", "webreplayd.py"}:
        problems.append("environment/web-replay: holds files other than the indexed replays, index.json, "
                        "acceptance.json and webreplayd.py")
    return problems


# upstream copies


def check_upstream(ctx: Context) -> list[str]:
    """Every upstream file that the host and dash scans leave out is pinned (UPSTREAM_SHA256 or another check)."""
    problems = []
    names = [n for n in ctx.repo_files() if under(n, UPSTREAM) and not under(n, PINNED_ELSEWHERE)]
    for name in names:
        want = UPSTREAM_SHA256.get(name)
        if want is None:
            problems.append(f"{name}: left out of the host and dash scans but not pinned (pin it in UPSTREAM_SHA256 "
                            "once it is shown to be the upstream file, or narrow UPSTREAM)")
        elif sha256_file(REPO / name) != want:
            problems.append(f"{name}: differs from its upstream pin in UPSTREAM_SHA256")
    problems += [f"{name}: pinned upstream file is missing" for name in sorted(set(UPSTREAM_SHA256) - set(names))]
    return problems


# repository wide scans


def _without_cpython_names(value):
    """layers.json with the CPython terminfo entries and CPYTHON_FILES blanked."""
    if isinstance(value, dict):
        path = value.get("path")
        if isinstance(path, str) and (CPYTHON_TERMINFO in path or path.endswith(CPYTHON_FILES)):
            return {k: ("" if k in ("path", "link") else v) for k, v in value.items()}
        return {k: _without_cpython_names(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_cpython_names(v) for v in value]
    return value


def scan_text(name: str, text: str) -> str:
    """The text the name and host scans read: the allowed spellings removed,
    and recorded exchanges reduced to their URLs, header names and metadata."""
    if name in NAMESPACE_FILES:
        text = NAMESPACE_RE.sub(lambda m: "ghcr.io//" if sha256_bytes(m.group(1).encode()) == NAMESPACE_SHA256
                                else m.group(0), text)
    if name == LAYERS_JSON:
        text = json.dumps(_without_cpython_names(json.loads(text)), indent=0)
    if recorded_replay(name):
        doc = json.loads(text)
        keep = [v for v in doc.values() if isinstance(v, str)]
        for exchange in doc.get("exchanges") or []:
            keep.append(f"{exchange.get('method')} {exchange.get('url')}")
            for response in exchange.get("responses") or []:
                keep += [str(h[0]) for h in response.get("headers") or []]
        text = "\n".join(keep)
    return text


def name_tokens(text: str) -> set[str]:
    """Words, adjacent word pairs and dotted, hyphenated or underscored names
    (with their parts), lower case; backslash escapes count as spaces. A
    name keeps a trailing underscore, so an environment variable prefix is
    not read as the bare name before it."""
    lowered = re.sub(r"\\[A-Za-z]", " ", text).lower()
    words = re.findall(r"[a-z0-9]+", lowered)
    tokens = set(words) | {f"{a} {b}" for a, b in pairwise(words)}
    for token in re.findall(r"[a-z0-9][a-z0-9_.-]*[a-z0-9_]", lowered):
        tokens.add(token)
        for sep in (".", "-", "_"):
            tokens.update(part for part in token.split(sep) if part)
    return tokens


def name_hits(text: str) -> set[str]:
    return {sha256_bytes(t.encode()) for t in name_tokens(text)} & DENY_SHA256


def check_names(ctx: Context) -> list[str]:
    """Deny listed words and word pairs anywhere in the repository (agreed exceptions only)."""
    problems = []
    for name in ctx.repo_files():
        if under(name, NAME_SKIP):
            continue
        text = ctx.scan_text(name)
        if text is None:
            continue
        hits = name_hits(text)
        if not hits:
            continue
        message = f"{name}: deny listed word or pair, sha256 {', '.join(sorted(h[:12] for h in hits))}"
        if under(name, RECORDS):
            ctx.warn("names", message + " (verbatim record)")
        else:
            problems.append(message)
    return problems


def allowed_host(host: str, name: str = "") -> bool:
    return (host in ALLOWED_HOSTS or host in NOT_HOSTS.get(name, ()) or host.endswith(RESERVED_SUFFIXES)
            or any(host == d or host.endswith("." + d) for d in RESERVED_DOMAINS))


def host_problems(name: str, text: str) -> list[str]:
    """Host names outside the allowed set, site paths and secret shaped strings."""
    text = text.replace("\\.", ".")  # regular expression spellings of host names
    found = {h.lower() for h in HOST_RE.findall(text)}
    found |= {h.lower().rstrip(".") for h in URL_HOST_RE.findall(text) if not IPV4_RE.match(h)}
    out = [f"host name {h}" for h in sorted(found) if not allowed_host(h, name)]
    out += [f"site path or secret shaped string {m.group(0)[:24]!r}" for m in SITE_RE.finditer(text)]
    return out


def check_hosts(ctx: Context) -> list[str]:
    """Host names, site paths and secrets outside upstream copies."""
    problems = []
    replay_index = read_json(ENV / "web-replay" / "index.json").get("instances") or {}
    recorded_files = {WEB_REPLAY_DIR + str(e.get("file")): (task, e) for task, e in replay_index.items()}
    for name in ctx.repo_files():
        if under(name, UPSTREAM):
            continue
        text = ctx.scan_text(name)
        if text is None:
            continue
        found = host_problems(name, text)
        if name in recorded_files:
            task, entry = recorded_files[name]
            recorded = {h.rsplit(":", 1)[0] for h in (entry.get("tunnels") or []) + (entry.get("plain") or [])}
            urls = {h.lower() for h in URL_HOST_RE.findall(text)}
            found += [f"exchange host {h} is not a recorded host of {task}" for h in sorted(urls - recorded)]
        if not found:
            continue
        if under(name, RECORDS):
            ctx.warn("hosts", f"{name}: {len(found)} findings (verbatim record), first {found[:3]}")
        else:
            problems += [f"{name}: {f}" for f in found]
    return problems


# prose and dashes


def _strip_code(line: str) -> str:
    return CODE_SPAN_RE.sub(" ", line)


def python_prose(text: str) -> list[tuple[int, str]]:
    """(line, text) of the comments and docstrings of a Python file."""
    out = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                out.append((token.start[0], token.string.lstrip("#")))
        tree = ast.parse(text)
    except (SyntaxError, tokenize.TokenError):
        return out
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out += [(first.lineno + i, _strip_code(line)) for i, line in enumerate(first.value.value.splitlines())]
    return out


def markdown_prose(text: str) -> list[tuple[int, str]]:
    out, fence = [], None
    text = HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    for number, line in enumerate(text.splitlines(), 1):
        marker = line.lstrip()[:3]
        if marker in ("```", "~~~"):
            fence = None if fence == marker else (fence or marker)
            continue
        if fence:
            continue
        out.append((number, _strip_code(line)))
    return out


def hash_comment_prose(text: str) -> list[tuple[int, str]]:
    return [(n, line.lstrip()[1:]) for n, line in enumerate(text.splitlines(), 1)
            if line.lstrip().startswith("#") and not line.startswith("#!")]


def toml_prose(text: str) -> list[tuple[int, str]]:
    out = hash_comment_prose(text)
    try:
        data = tomllib.loads(text)
    except ValueError:
        return out
    return out + [(0, line) for value in json_strings(data) for line in value.splitlines()]


def json_strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)
    elif isinstance(value, str):
        yield value


def json_prose(text: str) -> list[tuple[int, str]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return [(0, line) for value in json_strings(data) for line in value.splitlines()]


def prose_of(name: str, text: str) -> list[tuple[int, str]]:
    base = name.rsplit("/", 1)[-1]
    suffix = Path(base).suffix
    if suffix == ".py" or text.startswith(("#!/usr/bin/env python", "#!/usr/bin/python")):
        return python_prose(text)
    if suffix == ".md":
        return markdown_prose(text)
    if suffix == ".toml":
        return toml_prose(text)
    if suffix == ".json" or (suffix == ".lock" and text.lstrip().startswith("{")):
        return json_prose(text)
    if suffix in HASH_COMMENT_SUFFIXES or base in HASH_COMMENT_NAMES or text.startswith("#!"):
        return hash_comment_prose(text)
    return []


def dash_problems(line: str) -> list[str]:
    """Dash punctuation in one line of prose."""
    stripped = line.strip()
    if not stripped or TABLE_RULE_RE.fullmatch(line) or RULER_RE.fullmatch(line):
        return []
    found = []
    if EMEN_RE.search(line):
        found.append("em or en dash")
    for left, dashes, right in SPACED_RE.findall(line):
        a = left.lstrip("([{").rstrip(")]},.;:")
        b = right.lstrip("([{").rstrip(")]},.;:")
        if not (left and right):
            continue
        if len(dashes) == 1 and OPERAND_RE.fullmatch(a) and OPERAND_RE.fullmatch(b):
            continue  # a minus sign: n - 1, (1 - p)
        found.append("hyphen used as a dash")
        break
    if DOUBLE_RE.search(line):
        found.append("doubled hyphen")
    if TRAILING_RE.search(line):
        found.append("trailing hyphen")
    if LIST_RE.match(line):
        found.append("hyphen list marker")
    return found


def check_dashes(ctx: Context) -> list[str]:
    """No dash punctuation in repository prose (upstream copies and records aside)."""
    problems = []
    for name in ctx.repo_files():
        if under(name, UPSTREAM) or under(name, RECORDS):
            continue
        if recorded_replay(name):
            continue  # recorded third party exchanges
        text = text_of((REPO / name).read_bytes())
        if text is None:
            continue
        if EMEN_RE.search(text):
            problems.append(f"{name}: em or en dash")
        for number, line in prose_of(name, text):
            for what in dash_problems(line):
                if what != "em or en dash":
                    where = f"line {number}" if number else "string"
                    problems.append(f"{name} {where}: {what}: {line.strip()[:90]}")
    return problems


# runner

CHECKS = {
    "hygiene": check_hygiene,
    "bytecode": check_bytecode,
    "copies": check_copies,
    "counts": check_counts,
    "digest_pins": check_digest_pins,
    "harness": check_harness,
    "nel_pins": check_nel_pins,
    "build_context": check_build_context,
    "gen_assets": check_gen_assets,
    "gen_shingles": check_gen_shingles,
    "round_subsets": check_round_subsets,
    "run_kinds": check_run_kinds,
    "image_gate": check_image_gate,
    "protected_text": check_protected_text,
    "upstream": check_upstream,
    "names": check_names,
    "hosts": check_hosts,
    "dashes": check_dashes,
}


def run(only=None, *, strict_bytecode: bool = True) -> dict:
    """Run the checks; returns {"status", "checks": {name: problems}, "warnings"}."""
    ctx = Context(strict_bytecode=strict_bytecode)
    results = {}
    for name, check in CHECKS.items():
        if only and name not in only:
            continue
        try:
            results[name] = check(ctx)
        except Exception as error:  # a crash is a failure of that check, with its reason
            results[name] = [f"check crashed: {type(error).__name__}: {error}"]
    status = "PASS" if not any(results.values()) else "FAIL"
    return {"status": status, "checks": results, "warnings": ctx.warnings, "file_list": ctx.file_source or "none"}


def describe() -> str:
    lines = [f"{name}: {(fn.__doc__ or name).strip().splitlines()[0]}" for name, fn in CHECKS.items()]
    lines += ["", "byte copies: " + ", ".join(f"{a} = {b}" for a, b in COPIES + EXTRA_EQUAL),
              "left out of the protected text scan: " + ", ".join(PROTECTED_SCAN_SKIP),
              "upstream copies (no host or dash scan): " + ", ".join(UPSTREAM)
              + f"; {len(UPSTREAM_SHA256)} of their files pinned here, the rest by other checks",
              "verbatim records (WARN only): " + ", ".join(RECORDS),
              "name scan exceptions: " + ", ".join(NAME_SKIP)
              + "; the personal registry namespace in " + ", ".join(NAMESPACE_FILES)
              + "; CPython file names in " + LAYERS_JSON,
              f"allowed hosts: {len(ALLOWED_HOSTS)} (see ALLOWED_HOSTS)"]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", action="append", choices=sorted(CHECKS), help="run only this check (repeatable)")
    parser.add_argument("--list", action="store_true", help="print the checks and the scan exceptions")
    parser.add_argument("--json", action="store_true", help="print the whole report as one JSON object")
    parser.add_argument("--allow-untracked-bytecode", action="store_true",
                        help="ignore bytecode that a concurrent test run left in the tree (tests only)")
    args = parser.parse_args(argv)
    if args.list:
        print(describe())
        return 0
    report = run(set(args.only or ()), strict_bytecode=not args.allow_untracked_bytecode)
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
        return 0 if report["status"] == "PASS" else 1
    for name, problems in report["checks"].items():
        print(f"{'FAIL' if problems else 'PASS'} {name}" + (f" ({len(problems)} problems)" if problems else ""))
        for problem in problems:
            print(f"  {problem}")
        for warning in report["warnings"].get(name, []):
            print(f"  WARN {warning}")
    summary = {"status": report["status"], "failed": sorted(n for n, p in report["checks"].items() if p),
               "problems": sum(len(p) for p in report["checks"].values()),
               "warnings": sum(len(w) for w in report["warnings"].values()),
               "checks": len(report["checks"]), "file_list": report["file_list"]}
    print(json.dumps(summary, sort_keys=True))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
