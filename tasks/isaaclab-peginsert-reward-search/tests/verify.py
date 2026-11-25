"""Write the result of evaluate.py's outcome, for the agent and the Episode.

A complete evaluation scores the best recipe's successes / 1024. A fault of the submission, an
invalid file or scope, scores 0. Anything else, an infrastructure fault, writes no result and
fails verification.
"""

import json
import sys
from pathlib import Path

from orbit_verify import write

FEEDBACK_BYTES = 48 * 1024


def main() -> int:
    outcome_path, log_path, status = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
    if not outcome_path.is_file():
        print(f"no outcome; the evaluator ended with status {status}: verification error")
        return 1
    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
    if outcome["status"] == "candidate_invalid":
        result = {"reward": 0, "valid": 0, "problem": outcome}
        feedback = "Invalid submission, reward 0:\n" + json.dumps(outcome, indent=1, sort_keys=True)
    else:
        result = {
            "reward": outcome["reward"],
            "valid": 1,
            "exact_reward": outcome["reward"],
            "successes": outcome["successes"],
            "candidates": len(outcome["summaries"]),
            "best_candidate": outcome["best_candidate"],
            **outcome["candidate_rewards"],
            "summaries": outcome["summaries"],
        }
        lines = [json.dumps(summary, sort_keys=True) for summary in outcome["summaries"]]
        best = outcome["best_candidate"]
        lines.append(f"Best: candidate_{best} at {outcome['reward']:.6f}; this is the reward.")
        feedback = "\n".join(lines)
    write(result, feedback=feedback[-FEEDBACK_BYTES:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
