#!/usr/bin/env bash
# CPU self test of the RL stack in the d153 task image (V3_PLAN.md, WP-v3-2): the image step
# `build.py rl-check` runs it, and `apptainer exec <task SIF> bash /opt/task-tools/rl/selftest.sh`
# reruns it. CPU only, no weights, no network, nothing written outside a temporary directory.
# Follows the operator kit's selftest.sh (checks 1 to 7) on this image's paths, plus 8 to 12, and the
# kit's checks 8 and 9 as 13 and 14.
# One line per check; the exit code is the number of failed checks.
#   1  record: every pinned source at its commit, the patches applied, the lock installed
#   2  the Nemotron 3 parser fix is in SGLang, and the code the two other fixes target is absent
#   3  imports: torch, transformers, sglang, megatron.core, megatron.bridge, miles, the NemotronH shim
#   4  transformers version as pinned; Lightning's config parses to 52 layers and MTP pattern "*E"
#   5  Miles CPU tests: the nemotron3 loss mask (Lightning tokenizer) and the MTP shim
#   6  SGLang's Nemotron 3 reasoning parser tests
#   7  the exp2-lightning arguments, rendered by AutoEnvScaling here, parse with Miles' full parser;
#      AutoEnvScaling's repository paths (the AES_ROOT its launcher gives the Ray workers, the
#      rubrics) are /opt/rl/autoenvscaling in the rl venv
#   8  AutoEnvScaling and Harbor 0.23.0 in /opt/venvs/aes, AutoEnvScaling's repository paths are
#      /opt/rl/autoenvscaling there too; harbor_env d153 selects the d153 class, whose stop
#      destroys the sandbox whatever the delete flag
#   9  the Pi layer: its archive equals its record, and node and pi report their pinned versions
#  10  the launch guard's mount point is a real directory
#  11  symbol versions: no compiled module of the rl venv needs a glibc, libstdc++ or C++ ABI
#      version that this image's own copy of that library lacks (libraries outside the system
#      directories are left to check 12)
#  12  every shared object of the rl venv loads with dlopen(RTLD_NOW), so every needed library is
#      found and every symbol bound, and every top-level module with one imports (torch first,
#      the CUDA driver stub when no driver is mounted); a failure the operator's Miles image has
#      as well (locks/rl-builds.json reference_ext_failures) does not count, nor one of this base
#      that rl-pins.json ext_failures_on_this_base names with its reason
#  13  the exp2-lightning arguments of check 7, applied to the bridge provider as Miles' bridge mode does,
#      pass provider.finalize() (Megatron's TransformerConfig checks; the kit's 2026-10-30 smoke failed
#      there, which the parse of check 7 does not reach), with the alltoall dispatcher and the shared
#      expert overlap taken from the arguments
#  14  Megatron's MambaStack runs full activation recompute (patches/megatron/0001; without it the kit's
#      126k training step ran out of memory)
# Every interpreter runs with -B. `rl-check` runs this file while the image is still writable, so
# bytecode would stay in the image: in /opt/task-tools (check 8 imports d153rl from there), which
# the authority step refuses, and below the image's site directories (the system python's site
# imports _distutils_hack), which the guard refuses (stage build 418311, 2026-11-05). -I ignores
# PYTHONDONTWRITEBYTECODE, so the variable below covers only interpreters started without -I or -E.
set -uo pipefail
VENV=/opt/venvs/rl
PY=$VENV/bin/python
AESPY=/opt/venvs/aes/bin/python
PINS=/opt/d153/rl/rl-pins.json
RECORD=/opt/d153/image/rl.json
TOK=/opt/d153/rl-tokenizer
MILES=/opt/rl/miles
SGL=/opt/rl/sglang
export MILES_TEST_NEMOTRON3_TOKENIZER_DIR=$TOK HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
fails=0
result() {   # result NAME RC
  if [ "$2" = 0 ]; then echo "selftest PASS $1"; else echo "selftest FAIL $1 (rc=$2)"; fails=$((fails + 1)); fi
}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/d153-rl-selftest.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
export HOME=$WORK/home
mkdir -p "$HOME"

"$PY" -I -B - "$PINS" "$RECORD" <<'PY'
import json, sys
pins, record = (json.load(open(p)) for p in sys.argv[1:3])
for name, source in pins["sources"].items():
    got = record["sources"][name]
    assert got["head"] == source["commit"], (name, got["head"])
    assert bool(got["diff_bytes"]) == bool(source["patches"]), (name, got["diff_bytes"])
    assert [p["sha256"] for p in got["patches"]] == [p["sha256"] for p in source["patches"]], name
assert record["autoenvscaling"]["patched_tree_sha256"] == pins["autoenvscaling"]["patched_tree_sha256"]
print(json.dumps({k: v["head"][:12] for k, v in record["sources"].items()}))
PY
result "1 record" $?

(
  set -e
  S=$SGL/python/sglang/srt
  grep -q 'tool_start_token="<tool_call>"' "$S/parser/reasoning_parser.py"
  grep -q 'def parse_stream_end' "$S/parser/reasoning_parser.py"
  # 62dfaaa0e and cbcbef681 fix code that 77bf840 does not have (the static Mamba track buffer,
  # ForwardFlags fuse_mlp_allreduce); a re-pin to an SGLang that has it needs those fixes back.
  if grep -q 'mamba_track_indices_buf' "$S/layers/attention/hybrid_linear_attn_backend.py"; then exit 1; fi
  if grep -q 'get_forward()' "$S/models/nemotron_h.py"; then exit 1; fi
)
result "2 sglang fixes present" $?

"$PY" -I -B - <<'PY'
import importlib, sys
assert sys.version_info[:2] == (3, 12), sys.version
for name in ("torch", "transformers", "sglang", "sglang.srt.server_args", "megatron.core", "megatron.bridge",
             "miles", "miles.utils.mask_utils", "miles_plugins.megatron_bridge", "tomli_w", "autoenvscaling",
             "autoenvscaling.training.miles.rollout"):
    importlib.import_module(name)
from megatron.bridge.models.conversion.model_bridge import MegatronModelBridge  # noqa: F401
import torch
assert torch.__version__ == "2.11.0+cu130", torch.__version__
print("imports ok, torch", torch.__version__)
PY
result "3 imports" $?

"$PY" -I -B - "$PINS" "$TOK" <<'PY'
import json, sys
import transformers
from transformers import AutoConfig
expect = json.load(open(sys.argv[1]))["expect"]
got = ".".join(transformers.__version__.split(".")[:2])
assert got == expect["transformers_major_minor"], (transformers.__version__, expect)
c = AutoConfig.from_pretrained(sys.argv[2])
assert type(c).__name__ == "NemotronHConfig", type(c)
assert len(c.hybrid_override_pattern) == expect["lightning_layers"], c.hybrid_override_pattern
assert c.mtp_hybrid_override_pattern == expect["mtp_pattern"], c.mtp_hybrid_override_pattern
print("transformers", transformers.__version__, "pattern ok")
PY
result "4 transformers and Lightning config" $?

( cd "$MILES" && "$PY" -B -m pytest -q -p no:cacheprovider --noconftest -o addopts="" \
    tests/fast/utils/test_mask_utils_nemotron3.py tests/fast/backends/megatron_utils/test_nemotron_h_bridge_mtp.py )
result "5 miles nemotron3 mask and MTP shim tests" $?

( cd "$SGL" && "$PY" -B -m pytest -q -p no:cacheprovider -o addopts="" \
    test/registered/unit/parser/test_reasoning_parser.py -k "Nemotron3 or ForceNonempty" )
result "6 sglang Nemotron 3 parser tests" $?

( cd "$WORK" && "$PY" -I -B - "$WORK" "$TOK" "$MILES" "$PINS" <<'PY'
"""Render the exp2-lightning command line with AutoEnvScaling and parse it with Miles' parser."""
import json, os, shlex, subprocess, sys
from pathlib import Path
work, tok, miles, pins = sys.argv[1:5]
import autoenvscaling
from autoenvscaling.training.miles import launcher
from autoenvscaling.training.miles.config import PRESETS
from autoenvscaling.validation import rubric
root = Path(json.load(open(pins))["autoenvscaling"]["path"])
cfg = PRESETS["exp2-lightning"](hf_checkpoint=tok, save=os.path.join(work, "save"))
assert not cfg.problems(), cfg.problems()
assert Path(autoenvscaling.__file__).resolve() == root / "autoenvscaling" / "__init__.py", autoenvscaling.__file__
assert launcher.MilesLauncher(env={}, bridge_dir=work).environment(cfg)["AES_ROOT"] == str(root), launcher.REPO_ROOT
assert rubric.resolve_rubric("terminal-bench") == root / "rubrics" / "terminal-bench.toml"
script = os.path.join(miles, cfg.model_args_script)
model = subprocess.run(["bash", "-c", f'source "{script}"; printf "%s\\n" "${{MODEL_ARGS[@]}}"'],
                       capture_output=True, text=True, check=True).stdout.split("\n")
sys.argv = ["train.py", *[a for a in model if a], *cfg.train_args()]
from miles.utils.arguments import get_miles_extra_args_provider, hf_validate_args
from miles.backends.megatron_utils.arguments import parse_args as megatron_parse_args
from miles.utils.hf_config import load_hf_config
try:
    parsed = megatron_parse_args(extra_args_provider=get_miles_extra_args_provider())
except SystemExit:
    print("argument parsing failed:", shlex.join(sys.argv[:6]), "...")
    raise
checks = {"loss_mask_type": "nemotron3", "megatron_to_hf_mode": "bridge", "advantage_estimator": "dppo",
          "dppo_divergence_type": "tv", "dppo_divergence_threshold": 0.1, "lr": 1e-6, "kl_coef": 0.0,
          "entropy_coef": 0.0, "rollout_batch_size": 16, "n_samples_per_prompt": 16, "num_rollout": 300,
          "seq_length": 131072, "rollout_max_response_len": 16384, "tensor_model_parallel_size": 2,
          "context_parallel_size": 4, "expert_model_parallel_size": 8, "pipeline_model_parallel_size": 1,
          "num_layers": 52, "sglang_reasoning_parser": "nemotron_3", "sglang_tool_call_parser": "qwen3_coder",
          "sglang_sampling_defaults": "model", "sglang_enforce_disable_flashinfer_allreduce_fusion": True,
          "moe_token_dispatcher_type": "alltoall"}
bad = {k: (getattr(parsed, k, "<missing>"), v) for k, v in checks.items() if getattr(parsed, k, "<missing>") != v}
hf_validate_args(parsed, load_hf_config(tok))
assert "auto" in str(parsed.attention_backend).lower(), parsed.attention_backend
assert not bad, bad
print("exp2-lightning arguments parse:", len(sys.argv) - 1, "tokens; AES_ROOT", root)
PY
)
result "7 exp2-lightning arguments parse" $?

(
  set -e
  [ "$("$VENV/bin/harbor" --version 2>/dev/null | tail -1)" = "0.23.0" ]
  cd "$WORK"
  "$AESPY" -I -B - "$WORK" "$TOK" "$PINS" <<'PY'
import asyncio, json, os, sys
from importlib.metadata import version
from pathlib import Path
import autoenvscaling
from autoenvscaling.sandbox import harbor_e2b
from autoenvscaling.training.miles import launcher
from autoenvscaling.training.miles.config import PRESETS
from autoenvscaling.validation import rubric
from d153rl import harbor_env
work, tok, pins = sys.argv[1:4]
root = Path(json.load(open(pins))["autoenvscaling"]["path"])
# an editable install: the tree, not a copy in site-packages, so the launcher's AES_ROOT (the Ray
# workers' PYTHONPATH entry) and the rubrics are the tree's
assert Path(autoenvscaling.__file__).resolve() == root / "autoenvscaling" / "__init__.py", autoenvscaling.__file__
cfg = PRESETS["exp2-lightning"](hf_checkpoint=tok, save=os.path.join(work, "save"))
assert launcher.MilesLauncher(env={}, bridge_dir=work).environment(cfg)["AES_ROOT"] == str(root), launcher.REPO_ROOT
assert rubric.resolve_rubric("terminal-bench") == root / "rubrics" / "terminal-bench.toml"
assert version("harbor") == "0.23.0", version("harbor")
assert harbor_e2b.harbor_environment("d153") == {"import_path": harbor_env.IMPORT_PATH}
assert harbor_e2b.harbor_cli_env("d153") == harbor_env.IMPORT_PATH
cls = harbor_env.D153BrokerEnvironment
assert cls.type() == "d153" and not cls.__abstractmethods__
life = harbor_env.BrokerLifecycle()
ended = []
class Box:
    async def destroy(self):
        ended.append(1)
life.attach(Box())
asyncio.run(life.stop(delete=False))
asyncio.run(life.stop(delete=True))
assert ended == [1] and life.sandbox is None, ended
print("aes and harbor ok")
PY
)
result "8 AutoEnvScaling, Harbor 0.23.0 and harbor_env d153" $?

/usr/bin/python3.12 -I -B - "$WORK" <<'PY'
import hashlib, json, os, subprocess, sys, tarfile
work = sys.argv[1]
record = json.load(open("/opt/d153/pi-layer/pi-layer.json"))
pins = json.load(open("/opt/d153/rl/pi-layer.json"))
archive = os.path.join("/opt/d153/pi-layer", record["archive"])
data = open(archive, "rb").read()
assert hashlib.sha256(data).hexdigest() == record["sha256"] and len(data) == record["size"], "archive differs"
root = os.path.join(work, "layer")
with tarfile.open(archive) as tar:
    tar.extractall(root, filter="tar")
prefix = os.path.join(root, pins["layer"]["root"].lstrip("/"))
env = {"PATH": os.path.join(prefix, "bin") + ":/usr/bin:/bin", "HOME": os.path.join(work, "home")}
node = subprocess.run([os.path.join(prefix, "bin", "node"), "--version"], capture_output=True, text=True, env=env)
pi = subprocess.run([os.path.join(prefix, "bin", pins["pi"]["bin"]), "--version"], capture_output=True, text=True,
                    env=env)
assert node.stdout.strip() == pins["node"]["version"], node
assert pi.stdout.strip().splitlines()[-1].strip() == pins["pi"]["version"], pi
assert os.path.isfile(os.path.join(prefix, "bin", "npm")) or os.path.islink(os.path.join(prefix, "bin", "npm"))
print("pi layer ok:", node.stdout.strip(), pi.stdout.strip().splitlines()[-1])
PY
result "9 Pi layer" $?

( G=/opt/assets/d153-v3-gates; [ -d "$G" ] && [ ! -L "$G" ] )
result "10 launch guard mount point" $?

/usr/bin/python3.12 -I -B /opt/task-tools/build.py rl-elf >"$WORK/elf.txt" 2>&1
rc=$?
tail -1 "$WORK/elf.txt"
result "11 symbol versions fit this glibc and libstdc++" $rc

"$PY" -I -B /opt/task-tools/build.py rl-ext-check >"$WORK/ext.txt" 2>&1
rc=$?
grep -v '^rl-ext-check' "$WORK/ext.txt" | head -20
tail -1 "$WORK/ext.txt"
result "12 shared objects load and modules import" $rc

( cd "$WORK" && "$PY" -I -B - "$WORK" "$TOK" "$MILES" <<'PY'
"""The exp2-lightning arguments (rendered as in check 7) through the CPU steps of Miles' parse_args, applied to
the bridge provider as Miles' bridge mode does (model_provider._apply_bridge_runtime_config), then finalize()."""
import os, subprocess, sys
work, tok, miles = sys.argv[1:4]
from autoenvscaling.training.miles.config import PRESETS
cfg = PRESETS["exp2-lightning"](hf_checkpoint=tok, save=os.path.join(work, "save"))
script = os.path.join(miles, cfg.model_args_script)
model = subprocess.run(["bash", "-c", f'source "{script}"; printf "%s\\n" "${{MODEL_ARGS[@]}}"'],
                       capture_output=True, text=True, check=True).stdout.split("\n")
sys.argv = ["train.py", *[a for a in model if a], *cfg.train_args()]
from miles.backends.megatron_utils.arguments import parse_args as megatron_parse_args
from miles.backends.megatron_utils.arguments import set_default_megatron_args
from miles.utils.arguments import get_miles_extra_args_provider
args = megatron_parse_args(extra_args_provider=get_miles_extra_args_provider())
args.rank = 0
args.world_size = args.actor_num_nodes * args.actor_num_gpus_per_node
args = set_default_megatron_args(args)
args.variable_seq_lengths = True
if getattr(args, "moe_token_dispatcher_type", None) == "allgather":
    args.moe_token_dispatcher_type = "alltoall"
import miles_plugins.megatron_bridge  # noqa: F401  (registers the Miles NemotronH bridge)
from megatron.bridge import AutoBridge
from miles.backends.megatron_utils.model_provider import _apply_bridge_runtime_config
bridge = AutoBridge.from_hf_pretrained(tok, trust_remote_code=True)
provider = bridge.to_megatron_provider(load_weights=False)
_apply_bridge_runtime_config(provider, args)
assert provider.moe_token_dispatcher_type == "alltoall", provider.moe_token_dispatcher_type
overlap = bool(getattr(args, "moe_shared_expert_overlap", False))
assert provider.moe_shared_expert_overlap == overlap, (provider.moe_shared_expert_overlap, overlap)
provider.finalize()
assert not getattr(provider, "mtp_num_layers", None) and provider.num_layers == 52, (
    getattr(provider, "mtp_num_layers", None), provider.num_layers)
print("bridge finalize ok: dispatcher", provider.moe_token_dispatcher_type, "overlap", overlap,
      "layers", provider.num_layers)
PY
)
result "13 bridge provider finalize with the exp2-lightning arguments" $?

"$PY" -I -B - <<'PY'
import inspect
from megatron.core.ssm.mamba_block import MambaStack
src = inspect.getsource(MambaStack.forward)
assert hasattr(MambaStack, "_checkpointed_forward"), "MambaStack has no _checkpointed_forward"
assert "recompute_granularity == 'full' and self.training" in src, "MambaStack.forward never recomputes"
print("MambaStack full recompute present")
PY
result "14 Megatron MambaStack honors full recompute" $?

echo "selftest: $fails failed"
exit "$fails"
