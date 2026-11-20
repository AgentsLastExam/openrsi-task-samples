# Check rubric granularity and dependencies

Check granularity before freezing the proposal and again against the implemented
rubrics and reviewer prompt. A short title or one claim ID does not establish
atomicity. For each item, name the single scientific result, the evidence needed
to establish it, and any actual dependence on other results. Use the existing
proposal review notes and `tests/coverage.md`; do not add schema or reward fields.

### Prefer separately creditable results

For a multi-direction Science task, consider **10 or more rubrics** as a
planning reference, not a minimum, maximum, acceptance threshold or empirical
optimum. First identify the substantive results within the agreed scope; do not
start with a count and fill slots. Fewer than 10 should prompt another look for
bundled independent results and a brief explanation to the contributor, not
rejection. A single mathematical decision may legitimately have one item;
more than 20 may be justified too. Never expand the research scope to meet the
reference range or compress results to stay within it.

Draft separately assessable results before considering mergers. Sharing a
research direction, model, method, checker or evidence source is not sufficient
reason to merge them. Prefer separate credit when A can be established without
B; preserve real premises and avoid scoring a conclusion twice. Explain to the
contributor that this makes partial scientific progress visible and identifies
remaining gaps. Pass count is neither percentage solved nor a promise of gains
on every iteration. The Agent proposes the decomposition; do not ask the user
to invent a rubric count.

An explicit contributor preference for whole-result scoring can override this
default. Before adopting it, explain a concrete consequence (A is established,
B is unresolved, so the combined item earns no pass), recommend separate credit
where appropriate, and record the actual choice in existing proposal notes and
`tests/coverage.md`. Agreement to a broad direction or its evidence standard is
not explicit agreement to merge its independent results. Do not silently
reinterpret an already approved contract: propose a synchronized revision if
needed, preserving the published task until that revision is authorized.

Use concrete partial-success scenarios, not the label "atomic":

- Consider a coherent candidate that establishes result A with valid evidence but
  leaves result B unresolved. If A is a substantive part of the agreed goal and
  does not need B, A must remain eligible to pass. If one rubric bundles A and B,
  separate them while retaining both in the full completion requirement, unless
  the contributor explicitly chose whole-result scoring as described above. Describe
  the evidence that distinguishes A-only, B-only where possible, and neither;
  these may be hypothetical authoring cases, never invented measured results.
- If A really needs B as a premise, name that dependence and why it is necessary.
  An unproved needed premise still makes A unresolved. Do not assume away a hard
  result to create early points. Shared definitions are not a requirement that
  every other rubric, or the whole theory, has already passed. Check common
  context and the reviewer prompt for such accidental global conditions.
- Keep a result and the evidence that makes it scientifically valid together.
  An estimate and its justified uncertainty, or a conclusion and its derivation,
  are not two achievements. A joint law may legitimately cover several regimes;
  explain why it is one result, rather than bundling separable conclusions.
  Do not award extra points for formatting, literature collection, duplicated
  consequences, arbitrary grid points or simply naming intermediate steps.
- List any substantive relations hidden behind "all relations" or "overall
  consistency"; assess independent required relations separately where justified.
  Pure bookkeeping consistency earns no extra point. Preserve the scientific
  goal and every required obligation; an approved contract must not be silently
  split or weakened only in the generated task. Keep proposal, contract,
  rubrics and completion IDs aligned through the existing change process.

Record each item's partial-success example and expected verdict, its necessary
dependencies, and any reason it cannot be usefully split. These are checks of the
rules, not proof that the Judge implements them. Stage 9 reviews them against the
actual `pass_when`, shared context and reviewer instructions. Where evidence is
available, a later authorized calibration can test these cases; clearly distinguish
that measurement from a hypothetical example or stub transport test.

If every item truly depends on the same unsolved result, report that the task may
provide sparse pass-count feedback even with sensible granularity. Do not require
an arbitrary number of "easy" items, guarantee gains per iteration, or lower the
scientific standard to manufacture a staircase. Feedback can describe supported
intermediate work and the remaining gap without awarding a fractional pass.
Freeze criteria during a research run; after a criterion change, use a new task
version and do not count the changed score as research improvement.

