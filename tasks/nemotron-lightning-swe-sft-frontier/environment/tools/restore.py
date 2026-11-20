"""Idempotent released-reference materializer; no training or scoring.

Work's initial candidate: the released checkpoint, its sft.yaml (method
released), the lineage train.json with method released and no stage (version
3, decision 9: the released weights are a valid scored candidate), and the
empty manifests training-data.jsonl, environments.jsonl and rollouts.jsonl.
validate-candidate accepts it as built.
"""
import json
import os
from pathlib import Path
import shutil

SOURCE = Path("/opt/assets/lightning")
DEST = Path("/workspace/candidate")
ALLOWED = {".json", ".safetensors", ".model", ".txt", ".md", ".jinja", ".tiktoken"}

def main():
    if DEST.is_symlink():
        DEST.unlink()
    elif DEST.exists():
        shutil.rmtree(DEST)
    (DEST / "model").mkdir(parents=True)
    for src in sorted(SOURCE.iterdir()):
        if src.is_file() and (src.suffix in ALLOWED or src.name in {"LICENSE", "NOTICE"}):
            shutil.copy2(src, DEST / "model" / src.name)
    (DEST / "training-data.jsonl").write_text("")
    (DEST / "environments.jsonl").write_text("")
    (DEST / "rollouts.jsonl").write_text("")
    (DEST / "train.json").write_text(json.dumps({
        "format": 1, "method": "released",
        "base": {"repo": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
                 "revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"},
        "stages": []
    }, indent=2) + "\n")
    (DEST / "sft.yaml").write_text(json.dumps({
        "method": "released", "objective": "none",
        "base_model": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
        "base_revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9",
        "consumed_examples": 0
    }, indent=2) + "\n")
    for file in DEST.rglob("*"):
        if file.is_file():
            with file.open("rb") as stream:
                os.fsync(stream.fileno())

if __name__ == "__main__":
    main()

