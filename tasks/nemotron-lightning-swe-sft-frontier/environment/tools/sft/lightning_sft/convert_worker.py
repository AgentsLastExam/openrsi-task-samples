"""Conversion worker of ``convert-lightning`` (launched by ``lightning_sft.convert``).

Runs the pinned Bridge's ``scripts/conversion/run_conversion.py`` with its own
arguments after ``lightning_sft.patch_auto_bridge()``: every provider that
``AutoBridge.to_megatron_provider`` builds (the import's, the GPU export's,
the round trip's) has gradient accumulation fusion off when APEX is missing.
The work happens under the main guard only: the distributed checkpoint writer
spawns processes that import this file again.
"""
import sys
from pathlib import Path

CONVERSION = Path("/opt/bridge/scripts/conversion")
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def main(argv=None) -> None:
    here = Path(__file__).resolve().parent
    # this directory is a package, not a module root
    sys.path[:] = [p for p in sys.path if not p or Path(p).resolve() != here]
    for root in (str(CONVERSION), str(PACKAGE_ROOT)):
        if root not in sys.path:
            sys.path.insert(0, root)
    from lightning_sft import patch_auto_bridge

    patch_auto_bridge()
    import run_conversion

    run_conversion._configure_logging()
    run_conversion.main(argv)


if __name__ == "__main__":
    main()
