# Repository research

Use repository evidence to translate the approved semantic source into buildable inputs. This stage verifies facts; it does not reproduce the baseline or execute the project.

## Remote-first order

1. Normalize the official repository URL and reject mirrors unless the approved semantic source explicitly uses one.
2. Resolve the requested tag/branch/ref through the remote host and record the immutable 40-character commit SHA. The approved semantic source's final SHA remains authoritative if a moving branch advances later.
3. Inspect the tree and material files at that exact SHA through the forge API, raw immutable URLs, or remote Git object access.
4. Use a temporary, no-checkout or blob-filtered clone only when remote file APIs cannot answer a material question. Never prefer a contributor's unrelated local checkout over the approved remote ref.
5. Never run install hooks, imports, tests, training, project scripts, notebooks, or arbitrary commands from the remote repository during packaging research.

For each material claim, retain the immutable URL or repository-relative path, the SHA, and the fact it supports. Search results and default-branch pages are discovery aids, not evidence for the pinned ref.

## Facts to verify

- baseline implementation or official artifact;
- launch/benchmark/evaluation entrypoints and fixed configuration;
- dependency manifests, supported runtime/CUDA versions, and build instructions;
  verify that exact dependencies are available for the selected interpreter and
  platform, and that evaluator language and standard-library APIs match that runtime;
- data/checkpoint names, licenses, official download locations, and immutable official revisions where supported;
- exact candidate-owned files and any generated files or package-install behavior;
- public tests or benchmarks that can become a safe development proxy;
- commands that can be expressed without network at Agent/Verifier runtime;
- officially reported baseline results in the repository, releases, model cards,
  papers, or author-published result artifacts, still labeled not yet reproduced.

Repository evidence remains authoritative for code paths, commands, artifacts,
and evaluator behavior. Official papers, model cards, release notes, and
author-published result artifacts may establish a reported number. Record
whether that number exactly matches the Judge dataset, metric, aggregation,
units, and inference/training protocol. A nearby result with any material
difference is reference context, not a matched baseline claim.

## Baseline traceability record

Before Environment design, be able to state:

```text
official repository: <URL>
requested ref: <tag/branch/SHA>
resolved immutable ref: <40-character SHA>
baseline path/artifact: <repository path or immutable artifact>
entrypoint/config: <paths>
matched protocol evidence: <paths>
reported metric: <matched value and source; otherwise closest official value and protocol difference; otherwise not reported>
reproduction status: not yet reproduced
```

If the baseline exists only in an inaccessible private artifact, do not create
a replacement that changes the scientific comparison. Resolve or report the
exact implementation gap under the skill's Stage 6 decision rules. Any supplied
asset must retain the exact required artifact identity and have confirmed
provenance, license, and inclusion boundary.

## Reproducible packaging

Prefer this order for starting material:

1. Docker build from an exact repository ref plus pinned dependencies and immutable official asset revisions where supported;
2. a real prebuilt image only when the contributor explicitly supplies or approves that exact image and its contents are reviewable;
3. contributor-supplied local asset only when its provenance, license, and inclusion boundary are confirmed.

The generated directory must contain the complete build definition, evaluator
code, and redistributable task-owned evaluator assets needed by RSI-Harness. An
approved immutable gated Judge asset whose terms prohibit publication follows
the narrow runtime-retrieval contract in `verifier-design.md`; it is not an
undeclared external evaluator bundle. Do not substitute a fake registry,
repeated-character digest, undocumented runner path, or separately delivered
evaluator bundle merely because an actual Docker/GPU run is not available
during authoring.

An immutable Git ref alone does not pin package indexes, base images, datasets,
checkpoints, submodules, Git LFS objects, or generated assets. Use immutable
official revisions where the ecosystem supports them. Do not require file-hash
inventories merely to package a task. A real stable image tag is acceptable;
never invent or require an image digest. Treat apt package versions as a
portability choice supported by the selected image/repository evidence; apt
repositories commonly stop serving old point versions. Clean apt lists instead.

If a build needs private credentials, never put or expose them in task files,
build args, URLs, or image layers. Resolve credential transport, packaging,
delivery, and permissions under the skill's Stage 6 decision rules. Do not
mistake an approved Judge-runtime credential template for a build credential:
when an exact gated evaluation asset cannot legally be republished, retain its
immutable identity and use the Verifier reference's narrow retrieval contract.
Any supplied asset or exact prebuilt image must have
confirmed provenance, license, and inclusion boundary, and the image contents
must remain reviewable. If no safe delivery path exists and selecting one would
materially change a contributor-owned data or network boundary, apply the Stage
6 contributor gate. Otherwise resolve the packaging choice yourself; if an
external failure makes the invocation impossible, fail it without emitting an
assumptions result.

## Evidence changes approved semantics

Ask the contributor only when evidence changes one of these decisions:

- which baseline is scientifically appropriate;
- what workload/evaluator/metric is fixed;
- which files the candidate may change;
- what data/checkpoints are allowed;
- whether runtime network or an external service is scientifically necessary;
- whether the estimated complete run can fit the available compute.

Apply the skill's Stage 6 contributor-decision criteria and decision-category mapping to these
semantic changes. Ordinary implementation choices remain Agent-owned.
