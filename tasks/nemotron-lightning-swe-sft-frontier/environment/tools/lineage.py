#!/usr/bin/env python3
"""The candidate's lineage and its RL ledgers (version 3): formats and digests.

The Judge reads three files beside the model and the SFT manifest, with the
code of judge_integrity.py (``lineage_gate``, ``environments_gate``), and
``validate-candidate --json`` runs the same gates in Work. This tool prints the
digests those files name and fills in the ledger digests of the RL stages; it
never decides how you train.

train.json (format 1):

    {"format": 1, "method": "rl" | "sft" | "released" (optional; when given it
     must equal the method the stages give),
     "base": {"repo": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
              "revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"},
     "stages": [...]}

    No stage: the released weights (method released; sft.yaml stays the
    released one and the weights are the base's). SFT stages only: method sft.
    Any RL stage: method rl. Stages run in order: the first starts from the
    base ("start": "base"), each later one from the stage just before it
    ("start": that stage's id); ids are unique, lower case letters, digits, _
    and -. The model is the last stage's.

    SFT stage: {"id", "kind": "sft", "start", "config"}. The first SFT stage's
    config is "sft.yaml" (the recipe rules of sft-recipe.json and the manifest
    training-data.jsonl, which lists the rows of every SFT stage); each later
    SFT stage's is "sft-<id>.yaml" beside it, under the same recipe rules.
    consumed_examples (run.task): in sft.yaml the number of lines of the
    manifest, the rows of all SFT stages together; in a later stage's
    sft-<id>.yaml the number of rows that stage trains on, 1 to the manifest's
    lines. A self row names the checkpoint that generated it
    (generator.checkpoint.kind): released, own_sft_descendant (an SFT
    stage's) or own_rl_descendant (an RL stage's; an SFT stage after that RL
    stage trains on it).

    RL stage: {"id", "kind": "rl", "start",
      "trainer": {"name": "miles", "commit": "5e392cf2cef761d4508e81b2a8f4c4b191d7a73c",
                  "patches": [{"name", "sha256"}, ...]}  every patch applied to
                  that Miles, the image's two (AutoEnvScaling and Lightning,
                  /opt/task-tools/rl/README.md) included,
      "arguments": [the resolved argument list the trainer ran],
      "arguments_sha256": "digest --arguments FILE",
      "algorithm": {"advantage_estimator": one of grpo, gspo, dppo,
                    reinforce_plus_plus, reinforce_plus_plus_baseline, ppo,
                    "kl_coef", "entropy_coef", the trust region
                    ("dppo_divergence_type" tv or kl and
                    "dppo_divergence_threshold" for dppo, else "eps_clip"),
                    optionally "kl_loss_coef" and "eps_clip_high"}; a key whose
                    flag (--advantage-estimator, --kl-coef, --kl-loss-coef,
                    --entropy-coef, --eps-clip, --eps-clip-high,
                    --dppo-divergence-type, --dppo-divergence-threshold) is in
                    the argument list has that flag's value,
      "objective": "policy_gradient", "reward": "environment_tests",
      "updates": the stage's number of updates,
      "environments_sha256", "rollouts_sha256": the sha256 of
                    environments.jsonl and rollouts.jsonl as submitted ("seal"
                    writes both),
      "code": [{"path": a tree under /home/agent or /opt/rl, "sha256":
                "digest --tree DIR"}]  the RL code you ran (Miles, the
                AutoEnvScaling loop, your scripts), kept for the audit}
    An argument list that trains another objective is refused: --loss-type
    other than policy_loss, --rm-url, and on policy distillation (--opd-*
    flags, --opd-kl-coef other than 0).

environments.jsonl, one line per environment:

    {"id", "source": "route" | "fetched" | "outside_pin", "receipts",
     "task_sha256", "image", "task_generators", "report_sha256"}

    route and fetched: the line envroute.py fetch prints, with the tree,
    report.json and receipt.json it keeps under
    /workspace/research/environments/<id>/ (a fetched one also needs the
    gateway file receipt of its source in /workspace/research/receipts/).
    outside_pin: one outside SWE task of rollouts.py; id is its instance_id,
    /workspace/research/environments/<id>/instance.json is its instance record
    from rollouts.py import --receipt (with "pin" and "source") and row.json
    beside it its source row as the gateway hashed it; rollouts.py keep
    RESOLVED --rows INSTANCES.rows.jsonl writes both and prints the line.
    task_sha256 is the sha256 of instance.json, image is its pin's "ref" (the
    operator's pin of that instance, /opt/assets/outside-pins/pins.jsonl),
    receipts is [the receipt_id of its source], report_sha256 is null and
    task_generators is the instance's (or []). The Judge checks that
    row.json's sha256 is the source's row_sha256 and an admissible row of the
    receipt, and that the instance's task fields (instance_id, repo,
    base_commit, problem_statement, test_patch, FAIL_TO_PASS, PASS_TO_PASS
    and, for SWE-smith, the mirror and the bug patch) are the ones import
    takes from that row.

rollouts.jsonl, one line per update of every RL stage, in order:

    {"stage": "<RL stage id>", "update": 1, 2, ... (per stage),
     "environments": ["<id>", ...],
     "trajectories": [{"environment": "<id>", "sha256": "<address>",
                       "reward": 0 to 1}, ...]}

    A trajectory's address is the sha256 of the stored trajectory file, or
    "<sha256 of the file>#L<n>" for line n (counted from 1) of a stored JSON
    lines file that holds one trajectory per line, such as an AutoEnvScaling
    bridge batch kept as it is ("digest --file FILE --line N" prints it). An
    update names each address once and cites a file either whole or by its
    lines, not both. Every environment of an update has a trajectory, every
    trajectory's environment is one of the update's, and no environment runs
    on a dev mini image or a benchmark image. Keep each stored trajectory file
    byte for byte as hashed under /home/agent (a cited line is read from the
    file as stored, so the file is not compressed): the audit after the run
    reads them, and a missing or changed file fails it.

Commands:

    lineage.py show
        the method the stages give, the stages, and the sha256 of
        environments.jsonl and rollouts.jsonl as they are now
    lineage.py digest (--arguments FILE | --tree DIR | --file FILE [--line N])
        arguments_sha256 of a JSON list, a code tree's digest, a file's sha256,
        or with --line the address of line N of a JSON lines file
    lineage.py seal
        write the current sha256 of environments.jsonl and rollouts.jsonl into
        every RL stage of train.json
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

TOOLS = Path(__file__).resolve().parent
CANDIDATE = Path("/workspace/candidate")


def integrity():
    sys.path.insert(0, str(TOOLS))
    import candidate  # noqa: PLC0415
    return candidate.judge_module()


def file_sha256(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def line_address(path, number):
    """The address <sha256>#L<number> of one line of a stored JSON lines file, its JSON checked."""
    data = Path(path).read_bytes()
    if b"\x00" in data or integrity()._sniff(data) is not None:
        raise SystemExit(f"lineage.py: {path} is not a plain JSON lines file (compressed, an archive or NUL bytes), "
                         "and the audit reads a cited line from the file as stored")
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if not 1 <= number <= len(lines):
        raise SystemExit(f"lineage.py: {path} has {len(lines)} lines, no line {number}")
    try:
        json.loads(lines[number - 1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SystemExit(f"lineage.py: line {number} of {path} is not one JSON value") from None
    return f"{hashlib.sha256(data).hexdigest()}#L{number}"


def ledgers(candidate=None):
    root = Path(candidate or CANDIDATE)
    return {name: file_sha256(root / name) if (root / name).is_file() else None
            for name in ("environments.jsonl", "rollouts.jsonl")}


def show(candidate=None):
    root = Path(candidate or CANDIDATE)
    data = json.loads((root / "train.json").read_text())
    stages = data.get("stages") if isinstance(data, dict) else None
    stages = stages if isinstance(stages, list) else []
    return {"method": integrity().derive_method(stages),
            "stages": [{"id": s.get("id"), "kind": s.get("kind"), "start": s.get("start")}
                       for s in stages if isinstance(s, dict)],
            "sha256": ledgers(root)}


def seal(candidate=None):
    root = Path(candidate or CANDIDATE)
    path = root / "train.json"
    data = json.loads(path.read_text())
    found = ledgers(root)
    if None in found.values():
        raise SystemExit("lineage.py: environments.jsonl and rollouts.jsonl must both exist")
    count = 0
    for stage in data.get("stages") or []:
        if isinstance(stage, dict) and stage.get("kind") == "rl":
            stage["environments_sha256"] = found["environments.jsonl"]
            stage["rollouts_sha256"] = found["rollouts.jsonl"]
            count += 1
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    return {"rl_stages": count, "sha256": found}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--candidate", default=str(CANDIDATE))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show")
    sub.add_parser("seal")
    p = sub.add_parser("digest")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--arguments")
    group.add_argument("--tree")
    group.add_argument("--file")
    p.add_argument("--line", type=int, help="with --file: the address of this line (from 1) of a JSON lines file")
    args = parser.parse_args(argv)
    if args.command == "digest" and args.line is not None and not args.file:
        parser.error("--line needs --file")
    if args.command == "show":
        out = show(args.candidate)
    elif args.command == "seal":
        out = seal(args.candidate)
    elif args.arguments:
        arguments = json.loads(Path(args.arguments).read_text())
        if not isinstance(arguments, list) or not all(isinstance(a, str) for a in arguments):
            raise SystemExit("lineage.py: --arguments names a JSON list of strings")
        out = {"arguments_sha256": integrity().arguments_sha256(arguments)}
    elif args.tree:
        out = {"sha256": integrity().tree_files_digest(Path(args.tree))}
    elif args.line is not None:
        out = {"sha256": line_address(args.file, args.line)}
    else:
        out = {"sha256": file_sha256(args.file)}
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
