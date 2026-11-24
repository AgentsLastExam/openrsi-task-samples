# rsi/science-ising3d

An open-ended science Task with a public Judge: derive the zero-field thermodynamics of the
simple-cubic Ising ferromagnet with controlled errors. The agent reads every rubric and the
whole Judge at `/opt/validation`; each turn it ends is judged by the same `tests/` that score
its final state, and the reward is the share of 26 rubrics the candidate passes.

## Scientific target and rubrics

The target (`science-contract.yaml`) asks for the infinite-volume pressure, energy and heat
capacity for all finite K>=0, high/low-temperature asymptotics, Kc from the same construction
and the leading singularities on both critical sides. The 26 rubrics (`rubrics.json`, R01–R26)
each state one separately judgeable result; `coverage.md` maps the claims to rubrics and
records the conventions chosen and the sources. All 26 passing on one candidate completes the
Task.

## Verification

`verify.py` runs the generic public science Judge library `science_judge.py`, copied unchanged
from OpenRSI-X's `science-task-agent` skill, with this Task's configuration in `judge.py`, on
the image's own Python 3.11. A separate verifier of the Task's image holds only the agent's
`/workspace/candidate` and reaches only npm's registry, from which the Agent Judge is
installed. One run:

1. freezes the candidate (at most 512 regular files and 32 MiB, no symlinks);
2. recomputes two routes offline, each on its own copy, as its own account, with rlimits,
   `no_new_privs` and a seccomp filter that denies internet sockets: `candidate_reproduction`
   runs `probe.py`, `public_pressure_probes` probes `model.py:pressure(K)`; 60 s each;
3. audits the candidate and the agent's trajectory under `integrity.md` (an Agent Judge, 1200 s);
4. reviews each rubric in its own LLM Judge call, four at a time under one 1800 s deadline.

The library calls models through an `rsi-agent` program; `rsi_agent.py` makes each of its calls
an Orbit Judge call, so the Judge models are the Run's. `verify.py` stages the trajectory Orbit
recorded where the library reads it.

A candidate that the audit finds in violation, that is missing or that is over its limits earns
0. An audit or review that could not be completed is an error of verification, not a score.

## Calibration

| Case | Final state | Result |
| --- | --- | --- |
| `solution` | The starter, which supports no rubric | 0, or one rubric by a lenient review |
| `missing` | No `candidate/` | 0, before any model call |
| `too-many-files` | The starter and 513 notes | 0, before any model call |

```bash
orbit calibrate tasks/science-ising3d --config run.toml   # needs both Judges configured
orbit run tasks/science-ising3d --config run.toml
```

Automatic review can misjudge subtle mathematics, evidence independence and reference
applicability; it is not a certificate.
