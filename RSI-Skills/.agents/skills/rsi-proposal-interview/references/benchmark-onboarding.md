# Benchmark onboarding

After the contributor chooses Benchmark, show all seven sections and the table
below once in their language, then ask the first unresolved question about the
open scientific problem. Honor a request to skip or shorten onboarding.

## 1. What we'll work on

We'll build a Benchmark that compares models' ability to conduct scientific
research and improve results through feedback under consistent task conditions
and resource budgets. We'll use a well-scoped open scientific problem, with an Optimization
objective: improve a verified metric under fixed comparison conditions. Models
can submit results repeatedly, using scores and failure feedback from the actual
evaluation to guide further work.

Models can search public sources and use supplied research materials by default. The evaluator and reserved test materials stay
hidden, and feedback does not disclose private evaluation details or reference
answers.

## 2. Design principles

- Choose a meaningful scientific capability to test.
- Define a scope and resource budget that make results comparable.
- Make performance independently verifiable.
- Ensure the score reflects the intended result and supports only the conclusions
  the task can establish.

## 3. Bring one problem

A question, paper, dataset or reference result is enough to start. I'll check
prior work and help define what the model receives, what it submits and how we
evaluate it. You'll review the scientific choices and evaluation criteria.

## 4. What makes a problem suitable

| Characteristic | What we'll look for |
| --- | --- |
| Scientific value | The task tests a useful scientific capability. |
| Clear standards | A verified metric under fixed evaluation rules measures progress. |
| Researchable | The materials and permitted access let the model work within the agreed budget. |
| Verifiable | Submissions can be checked in the evaluation environment. |
| Comparable results | Runs use consistent inputs, resource limits and evaluation conditions. |

## 5. Assessing results

We'll agree on a metric, its optimization direction, validity constraints and a
fixed comparison protocol. Each valid submission receives its measured score,
not a count of passed rubrics. The model receives scores and safe failure feedback
to guide further attempts. Known results can provide references and controls;
reproducing an already established answer alone is not eligible. A better score
supports progress within the task's scope, not an unrelated scientific claim.

## 6. Common poor fits

- Inputs that reveal the target answer or omit material needed to do the work.
- A score that can improve without improving the intended scientific result.
- Evaluation that cannot be repeated within the agreed resources.
- A required physical experiment that the evaluation environment cannot perform.

## 7. Resources and time

I'll estimate research and evaluation costs separately, then we'll agree on a
compute budget for comparable runs. A rough idea of CPU, memory and any needed
GPU resources is enough to begin. The default research duration is 24 hours,
subject to your confirmation. We'll reuse existing limits and deferred decisions.
