"""``convert-lightning``: Megatron-Bridge's checkpoint conversion launcher with this image's worker.

Same command line, checks, executors and NeMo Run experiment as the pinned
Bridge's ``scripts/conversion/setup_conversion.py`` (``import``, ``export``,
``roundtrip``; ``--executor local|slurm``, ``--device cpu|gpu``). The one
difference: the task it launches is ``lightning_sft/convert_worker.py``,
which runs the same upstream worker (``run_conversion.py``) with every model
provider passed through ``lightning_sft.fix_provider`` (no APEX on this image:
gradient accumulation fusion off). Unchanged, the import of the base fails in
this image when the model is built.

After a successful ``export`` (not detached) the launcher finishes the
exported model with ``lightning_sft.finish_export``: an export that lacks
exactly the base's MTP tensors gets the released ones, the tensors are
checked against the base given as ``--hf-model``, then the base's
``config.json`` replaces the one the Bridge export synthesized from the
training run (``max_position_embeddings`` equal to the training length,
which the Judge's serving refuses), the base's identity files and notices
are copied in unchanged, and the files are made readable. A
tensor set that is not the base's fails the command and leaves the export
as written.
"""
from __future__ import annotations

import json
import logging
import shlex
import sys
from pathlib import Path

from lightning_sft import finish_export

CONVERSION = Path("/opt/bridge/scripts/conversion")
WORKER = Path(__file__).resolve().with_name("convert_worker.py")
logger = logging.getLogger(__name__)


def finish_exported(args) -> dict:
    """The candidate side of an export (``finish_export.finish``); a
    mismatch ends the command with its reason."""
    try:
        report = finish_export.finish(Path(args.hf_path), Path(args.hf_model))
    except finish_export.ExportMismatch as error:
        raise SystemExit(f"convert-lightning: {args.hf_path} is not a complete candidate model: {error}") from None
    print(json.dumps({"status": "finished", **report}, sort_keys=True), flush=True)
    return report


def conversion_modules(directory: Path = CONVERSION):
    """The upstream launcher module (its sibling modules import by plain name)."""
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    import setup_conversion

    return setup_conversion


def with_worker(task, worker: Path = WORKER):
    """The launched task with this image's worker in place of the upstream one."""
    task.path = str(worker)
    return task


def main(argv=None) -> None:
    setup = conversion_modules()
    run = setup.run
    args = setup.build_parser(include_execution=True).parse_args(argv)
    setup._validate_args(args)
    env_names = setup._parse_env(args.env)
    mounts = setup._parse_mounts(args.mount)
    executor = setup._build_executor(args, env_names, mounts)
    task, worker_args = setup._build_task(args)
    task = with_worker(task)
    experiment_name = args.experiment_name or f"conversion-{args.command}-{args.device}"
    logger.info("Conversion command: %s", shlex.join(["python", task.path, *worker_args]))
    logger.info("Executor: %s; device: %s", args.executor, args.device)
    with run.Experiment(experiment_name) as experiment:
        experiment.add(task, executor=executor, name=f"{args.command}-{args.device}")
        if args.submission_dry_run:
            experiment.dryrun()
            return
        experiment.run(detach=args.detach, tail_logs=not args.detach)
    if args.detach:
        if args.command == "export":
            logger.warning("Detached export: once it has ended, finish it with python -m "
                           "lightning_sft.finish_export --hf-path %s", args.hf_path)
        return
    setup._raise_on_failed_tasks(experiment)
    if args.command == "export":
        finish_exported(args)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
