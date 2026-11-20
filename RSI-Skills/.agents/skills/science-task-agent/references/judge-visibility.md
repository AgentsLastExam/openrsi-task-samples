# Science tracks and Judge visibility

Every approved proposal selects Discovery (`science_track: scientific_discovery` in its YAML)
or Benchmark (`Science | Track | benchmark` in its proposal table).
Missing choice is a contributor decision, not an inferred visibility flag.

| | Scientific Discovery (`scientific_discovery`) | Benchmark (`benchmark`, Benchmark proposal) |
| --- | --- | --- |
| Evaluation | Scientific rubrics, integrity audit and LLM verdicts | General evaluator, validity checks and verified metric |
| Reward | Count of scientific rubrics passed | Fixed scalar metric; maximize or minimize |
| Work sees | Public rubrics, Judge, sources and checking prompts | Goal, metric/direction, constraints, submission interface and safe feedback |
| Private | Runtime credentials | Evaluator code, reserved instances, reference answers and credentials |
| Work network | Public research by default | Public research by default |
| Judge network | Existing Science model-access policy | General no-network default; separately declared exceptions |

## Scientific Discovery

Keep `visibility = "public"`, `model_access = true` and the agreed Judge model;
omit `clean_image`. Work reads trusted standards at `/tests` and can use the
`--recompute` preview. Follow [public-science-runtime.md](public-science-runtime.md).
The existing rubric scoring and external-confirmation behavior are unchanged.

## Benchmark

Follow [benchmark-task.md](benchmark-task.md). Use the General hidden clean-image
Judge defaults; no Science Judge model or rubric library. The complete approved
proposal (`tests/proposal.md`) and private evaluation assets stay in `tests/`. Required task conditions
and the metric are public in `instruction.md`; hiding implementation does not
justify hiding requirements the researcher must satisfy.

The General Harness returns Judge stdout/stderr and the score. Keep feedback
useful for iteration while withholding private cases and answers. Test actual
output, including error paths, rather than relying on a declaration of secrecy.
Work may search public sources; intentionally obtaining hidden evaluation assets
is prohibited. This runtime packaging does not prevent discovery of material
already published on the web and does not change Discussion publication rules.

Older rubric-scored Benchmark contracts retain their recorded visibility,
restricted model-generated failure feedback and scoring until explicitly migrated.
Do not apply new metric semantics to their completed runs.
