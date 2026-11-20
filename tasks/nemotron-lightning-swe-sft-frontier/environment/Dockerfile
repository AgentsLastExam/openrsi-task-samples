# d153 task image (DESIGN_v3 1.3, 2.4; interface I14). Every input is pinned: the two
# base images by digest here, every downloaded file by URL and sha256 in sources.json,
# bootstrap.json and locks/. tools/build.py holds the steps; `build.py apptainer-def`
# turns this file into an Apptainer definition for the M1 stage builds on the cluster.
# The task image adds no ENV: build time variables are passed per command by build.py
# (and the FORCE_BUILD variables on the `train-ext` and `work` lines below, for those
# commands only), so the Judge's serve stack runs in exactly the environment of its pinned
# image (the offline flags of Work and Judge belong to task.toml, not to the image).
# .dockerignore keeps bytecode out of every COPY; `build.py apptainer-def` refuses a context
# that holds any (Apptainer cannot exclude files), and the d153 and authority steps check it.
# The Work agent (Claude Code) is not part of the image: the harness copies the operator's
# standalone native build into the run, so the image needs no node runtime (bootstrap.json).

# L_agent build stage: the OpenHands runtime layer rebuilt from locks/oh-runtime.lock at
# the same absolute paths as in the SWE-bench images (runtime/layers.json, l_agent
# recipe sif_stage; runtime/build_runtime_tree.py is a byte copy of
# setup/build_runtime_tree.py). Its l_agent.tar.gz must equal the layers.json pin.
FROM mirror.gcr.io/swebench/sweb.eval.x86_64.django_1776_django-12050@sha256:34773901589784072af940b29697018dc17b32e37b4ff135a153c99ac2c38dec AS l-agent
COPY runtime/build_runtime_tree.py tools/d153nel/layers.py locks/oh-runtime.lock /d153build/
RUN umask 022 && /opt/miniconda3/bin/python3.11 -B -I -S /d153build/build_runtime_tree.py inner-build --fetch \
    --lock /d153build/oh-runtime.lock --store /d153build/store --out /d153build/out --variant std \
    --exclude /tmp --exclude /var/tmp

# The task image, FROM the pinned vllm/vllm-openai:v0.26.0 (index digest; amd64 manifest
# and config digests in sources.json). That image is the Judge's serve stack, unchanged:
# /opt/venvs/judge-serve/bin/python is its own /usr/bin/python3.12, and `guard` proves
# that nothing added below changed one of its files. The environment files of the
# Judge's protocol identity are regular file copies below /opt/d153/environment (the
# root tests/evaluator.py reads inside the image; `build.py d153` checks their pins).
FROM docker.io/vllm/vllm-openai@sha256:ffb2d59b1c059a5bd8d781320c9f5189de8293693b7d95da54befddaa54abf52 AS task
COPY tools/ /opt/task-tools/
COPY sources.json bootstrap.json data-policy.json model-files.json dev.jsonl workspace-source.json sft-recipe.json pool-excluded.json /opt/task-tools/
COPY locks/ /opt/locks/
COPY runtime/layers.json /opt/d153/layers/layers.json
COPY runtime/layers.json /opt/d153/environment/runtime/layers.json
COPY locks/verify-mirror.lock locks/judge-serve.txt locks/nel-judge.txt /opt/d153/environment/locks/
COPY swebench/ /opt/task-tools/swebench/
# The recorded web replays of the Work dev verify (decision 13); only a stage build may leave
# them out (`apptainer-def --allow-missing-web-replay`), the official build needs them.
COPY web-replay/ /opt/d153/web-replay/
COPY nemotron-source.tar.gz /opt/nemotron-source.tar.gz
# Version 3 (WP-v3-2): the RL stack's pins (rl/rl-pins.json, rl/pi-layer.json), the vendored
# AutoEnvScaling tree, the vendored Megatron-LM commit (used when its fetch fails), the patches
# and the aes lock's constraints; the steps rl, rl-ext, aes, pi and rl-check read them here.
COPY rl/ /opt/d153/rl/
COPY --from=l-agent /d153build/out/l_agent.tar.gz /opt/d153-build/l_agent.tar.gz
# The image's own /etc/hosts names the loopback addresses. With the operator's
# APPTAINER_NO_MOUNT=bind-paths no host file covers it (also under --net with
# no network, measured 2026-10-06), and it was empty, so localhost did not
# resolve for torch rendezvous, gloo or local servers. `build.py apptainer-def`
# writes it by %files (RUNTIME_BOUND_FILES).
COPY hosts /etc/hosts
# HOME for Work (agent-home.sh): Apptainer sets HOME to a 64 MiB private tmpfs
# under --containall and refuses HOME from --env; an env script runs after that.
COPY agent-home.sh /.singularity.d/env/99-zz-agent-home.sh
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py pristine
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py apt
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py bootstrap
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py nel
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py judge-serve
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py flash-serve
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py layers
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py mirror
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py d153
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py train
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py cuda
# `train-ext` compiles transformer-engine-torch 2.17.1 from the Bridge lock's sha256 pinned
# sdist. Its setup.py, like the three below, first tries to download a prebuilt wheel from the
# project's GitHub releases (not in any lock, no hash) unless NVTE_PYTORCH_FORCE_BUILD is TRUE;
# the variable holds for this command only (no ENV). That release has wheels only for other
# torch builds today (HTTP 404 for 2.13.0+cu130, cp312), so the variable leaves the cost
# unchanged. Build cost, measured 2026-10-05 in the task stage image with the variable and no
# network (MAX_JOBS 2 on 2 cores): 542 CPU s (279 s wall); without it the same build first
# printed the guessed release URL.
RUN NVTE_PYTORCH_FORCE_BUILD=TRUE /usr/bin/python3.12 -I -B /opt/task-tools/build.py train-ext
# `work` compiles the train venv's remaining CUDA extension builds. The setup.py of mamba-ssm,
# causal-conv1d and fast-hadamard-transform first tries to download a prebuilt wheel from the
# project's GitHub releases (not in any lock, no hash) unless its FORCE_BUILD variable is TRUE;
# with it they compile from the Bridge lock's sources: the sha256 pinned sdists of mamba-ssm
# 2.3.2.post1 and causal-conv1d 1.6.2.post1 and fast-hadamard-transform 1.1.0 at git commit
# 1cc807efbd6cc001df359822d60bf6052dd66859. The variables hold for this command only (no ENV).
# Build cost, measured 2026-10-05 in the task stage image with these variables and no network
# (nvcc 13.3, the 9 GPU targets of each setup.py, MAX_JOBS 2 on 2 cores): causal-conv1d 1923 CPU s
# (995 s wall), fast-hadamard-transform 687 CPU s (357 s wall), mamba-ssm 524 CPU s for 1 of its 9
# targets, so about 4700 CPU s for all 9 (INFERRED). About 2 CPU hours in total; with MAX_JOBS 16
# and nvcc's 4 threads per source file on 64 cores about 5 to 10 min of wall time, bounded by the
# slowest file (INFERRED). No release wheel exists today for this torch (2.13, cu13, cp312: HTTP
# 404), so without the variables the build compiled the same sources after a GitHub lookup; the
# variables remove that lookup and its future answers and leave the cost unchanged.
RUN MAMBA_FORCE_BUILD=TRUE CAUSAL_CONV1D_FORCE_BUILD=TRUE FAST_HADAMARD_TRANSFORM_FORCE_BUILD=TRUE \
    /usr/bin/python3.12 -I -B /opt/task-tools/build.py work
# Version 3 (V3_PLAN.md, Work image): the RL stack of the operator's Miles image for Lightning,
# as a venv on this base (not a second base image: the Judge's serve stack is this image's base,
# and the Miles image is Ubuntu 24.04, glibc 2.39, against this base's glibc 2.35; both CUDA 13.0
# with torch 2.11.0 from the cu130 index). `rl` installs locks/rl.txt (made from the Miles image's
# facts) and the pinned sources with their patches; `rl-ext` rebuilds from source, at the same
# version, what cannot load on glibc 2.35 (each build's FORCE_BUILD style switch comes from
# rl/rl-pins.json build_recipes and holds for that build's command only, as on the `work` line);
# `aes` is Harbor 0.23.0 in its own venv with AutoEnvScaling installed editable from its tree in
# /opt/rl (so its repository paths are that tree's in both venvs); `pi` packs the Pi runtime layer
# into one archive (no node runtime on the image's path); `rl-check` runs the CPU self test.
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py rl
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py rl-ext
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py aes
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py pi
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py rl-check
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py assets
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py workspace
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py guard
RUN /usr/bin/python3.12 -I -B /opt/task-tools/build.py authority
WORKDIR /workspace
