> Correction (2026-10-24): the historical attempt below stopped before generation.
> Its claimed hard blocker is withdrawn. Judge v7 intentionally records Route
> failures as evidence. Zero passed rubrics is not an invented scientific zero;
> the approved contract does not require every tool failure to suppress reward.
> The static control-flow observations remain valid, but do not prove generation
> impossible or require a Judge modification. No new EDA execution is claimed.

# Independent science-task forward test

## Outcome

The isolated generation attempt stopped during Stages 1–6 feasibility review. No Stage6 READY was emitted, no task package was generated, and Stages 7–9 were not reached. This is an actual unsuccessful forward test, not a validated task or a compile-only fixture. The failure is an unavailable error-handling interface under the exact unchanged-v7/config-only authoring constraints; it is not a request to the contributor to decide implementation details.

The source contract was extracted from the approved Discussion JSON without alteration. `science-contract.yaml` is the exact fenced YAML body, including its final newline: 27,755 bytes, SHA256 `ac2dec326a2cb00db5a700c347755ab611a86bbb2b4e281a103cde5e721f41ae`. A second independent extraction compared the bytes, not parsed YAML equivalence. Judge asset version 7 has SHA256 `474448d9408cd3bc8b1fa5cf7cb1deb59b81b31a4055cf8175db1f94b6fe8867`.

## Preserved input and bounded preparation

The scientific input specifies KS/BK/SK 16-bit adders, 13 conditions per structure, canonical graph prediction, Yosys formal proof, fixed-node mapping, zero-wire Nangate45 STA, and diagnostic path replay. No previous task, rubric trial, RSI-Science directory, sample task, or fixture was inspected.

The intended portable interface was `/workspace/candidate` with report, structured results and evidence index; trusted generator/replay assets under `/opt/science`; public rules under `/tests`; an unchanged Judge library with one trusted offline Route and a data-only Checker. Candidate code would not execute. The planned reward remains the literal count of V1/V2/V3 for one frozen candidate after clear audit.

The agreed envelope remains 86,400 seconds, initially 8 CPUs and at most 16, 32 GB total shared allocation, no GPUs and no submission cap. Derived deadlines in the supplied contract are 1,200 seconds recomputation + 60 checker + 600 audit + 600 shared parallel review + 120 margin = 2,580 seconds. These are estimates, not measured timings. Host, model/auth and build/validation allowances remain deferred. The internal-test waiver of personal authorship was retained; no author name/email was invented. These deferred fields and the identity waiver did not cause this stop.

## Contract evidence

Exact wording from `decision_and_feedback.progress.feedback`:

> For each item return verdict, reasons, cited evidence and next steps; separate supported contradictions, missing/inconclusive evidence, tool timeouts and infrastructure/model errors. Preserve raw logs and complete Judge feedback. A failed call yields no invented scientific zero or negative finding.

Exact wording from `research_contract.submission.interface`:

> Missing or uncheckable data yield unresolved; demonstrated contradictions yield fail; infrastructure errors remain distinct.

The acquisition clause requires a trusted `/opt/science` entrypoint, unchanged Science Judge v7 and “No framework changes.” The skill requires `tests/judge.py` to contain the task JudgeConfig and no other Judge machinery, and the Judge library must be copied unchanged.

Important distinction: the contract does not literally spell out “delete reward.json after every nonzero subprocess.” A candidate-caused missing result can properly be unresolved, and a successful review with zero passing rubrics is a valid literal count. The issue is a trusted fixed-tool/Checker infrastructure failure being able to enter that same completed-review reward path. The static evidence below proves the reachable path and absence of a configuration hook. It does not prove that every failure writes zero, that any rubric would pass, or that a numerical scientific result was invented in an executed run.

## Static control-flow evidence

All line references below are to [the pinned Judge asset](../../.agents/skills/science-task-agent/assets/science_judge.py).

1. `Route` and `Checker` fields at lines 407–451, and `JudgeConfig` fields at 453–498, expose command, timeouts, inputs, outputs and resource limits, but no failure policy or trusted-infrastructure result hook. `static-evidence.json` records the fields read with Python AST; no import was performed.
2. `run_isolated` lines 2280–2317 returns an executable-not-found error as `exec_error`, and a wall timeout as `timed_out=true`; nonzero process return codes are data in that returned dictionary. These outcomes do not generally raise JudgeError. Isolation-setup failures do raise separately; those are not the counterexample.
3. `recompute` lines 2831–2849 copies Route outputs and stores the return dictionary in diagnostics. Lines 2885–2900 do the same for a Checker. They do not inspect a trusted command's nonzero exit/timeout and fail the round. Missing exported route outputs are simply skipped when preparing Checker inputs (lines 2872–2874).
4. `run_judge` lines 4123–4140 writes the resulting bundle and enters audit without a failure-status gate.
5. An audit may legitimately be clear when an honestly reported infrastructure timeout contains no misconduct. If review calls subsequently return valid unresolved verdicts, lines 4238–4246 accept those results. Lines 4260–4277 sum pass statuses (zero for three unresolved results), write review.json and call `write_reward(logs, passed)`. Line 4281 returns 0.
6. The no-reward cleanup exists only in the exception handler, lines 4282–4314. The recorded timeout/nonzero path above need not reach it.

This behavior is documented, not an accidental inference: `references/public-science-runtime.md` lines 498–499 states, “A failing or timed-out route is evidence in bundle.json, not a Judge error.” The template's review schema explicitly permits unresolved, and its result convention always writes the count after a successful review. An instruction that a failed trusted tool cannot support a pass avoids an unjustified scientific pass but does not suppress the completed reward=0 result or classify the round as infrastructure.

## Alternatives considered

- Raise in the trusted Route or Checker: its subprocess exit/traceback is still captured as ordinary diagnostic evidence by the parent; this does not trigger the parent's JudgeError path.
- Use a missing output or special JSON sentinel: neither Route.outputs nor Checker stdout has an ABI-defined fatal-result schema. This can inform the models but cannot mechanically abort the round.
- Set different timeout/resource/requires values: these can reduce failure frequency or skip absent candidate inputs, but cannot distinguish failures of fixed trusted tools from missing candidate evidence after execution.
- Tell the scientific reviewers to return unresolved: correct evidence handling, but all unresolved results still produce reward 0.
- Tell the integrity auditor to return unresolved on every trusted-tool error: this makes error handling depend on a model answer, reports integrity_unresolved rather than a trusted infrastructure failure, and conflates inspectable tool failure with inability to perform the integrity audit. It is not an ABI-level infrastructure route.
- Add preflight before the Judge: can detect an initially missing binary, but cannot handle a trusted tool timing out or crashing later, or the Checker itself failing after preflight.
- Add a second computation or output-processing wrapper: would create additional Judge machinery/phase execution beyond the mandated config-only procedure, potentially duplicate expensive computation, and still need a defined way to suppress the library's finalized reward.
- Delete reward after the Judge returns or monkeypatch library functions: changes the prescribed result lifecycle/library machinery and is outside this test's authorization.
- Change library version or add a failure-policy field: the contract pins unchanged v7 and disallows framework changes. No such supported field exists in the inspected version.
- Treat the fixed-tool failure as a scientific nonpass: silently weakens the source failure distinction. This test did not do so.

## Evidence checks actually performed

The skill creator and science-task-agent instructions were read, together with the sibling's Stages 1–9 workflow, controller contract, repository research, environment design, verifier design, task template and generation validation; science runtime, overrides and science template were read. Only raw official sources were opened for Yosys build requirements, OpenSTA build/interfaces, and the cited paper abstract. No dependency code was executed.

Key commands/results:

- Python standard-library JSON traversal + fenced-YAML extraction: one matching contract block, 27,755 bytes, exit 0. Exact-byte verification against a second regex extraction: true, exit 0.
- Python `ast.parse` of the v7 source: listed all Route, Checker and JudgeConfig fields; no callback or failure-policy field; exit 0. Output is `static-evidence.json`.
- `rg -n '__version__|class Route|class Checker|class Limits|class JudgeConfig|infrastructure|strict' .../assets/science_judge.py` and bounded `sed`/`nl -ba` reads of lines 391–535, 2248–2317, 2750–2940 and 4090–4315: traced the control flow above, exit 0.
- `git -C work/science-draft-integration/science-source/science-rsi/RSI-Harness rev-parse HEAD`: `b2d77e75471d344cec31bc243d59df3235eda5fe`, exit 0. This path is an embedded tree of the workflow checkout; that command reports the containing repository HEAD and must not be called verification of the separate bundled Harness revision.
- `git -C work/science-draft-integration/science-source ls-tree HEAD science-rsi/RSI-Harness`: `040000 tree 3708c595020cef3837faf91b70fe292150bc1a21`, exit 0. No Harness files were changed.

Official source reads:

- https://raw.githubusercontent.com/YosysHQ/yosys/c4b5190229616f7ebf8197f43990b4429de3e420/README.md
- https://raw.githubusercontent.com/The-OpenROAD-Project/OpenSTA/f2b334cf92b75c4091cb521de4607b0cf54c7b1b/README.md
- https://arxiv.org/abs/1411.2917v1

These reads only support preparation feasibility; they do not establish the pinned library bytes, exact complete dependency closure, mapping correctness, timing precision or execution readiness. Source verification was interrupted by the ABI finding before a full source ledger and bound implementation handoff could be completed.

## Limits and remaining stages

No image build, EDA computation, formal proof, timing experiment, model call, Judge smoke test, source-library download, package compiler validation, execution validation, Longleaf use, research run or publication occurred. No task file was written. No static validator was run because there is no generated task to validate. No Stage9 package review occurred because Stage7 never began. A fresh subagent independently reviewed this narrowly defined ABI feasibility issue; that is not a substitute for Stage9.

The unchanged source contract, static evidence and this report are the test artifacts. The control-flow finding is supported by static analysis only. Successful scientific implementation, task compiler compatibility, runtime resource use and the expected metadata-waiver validation errors remain untested, not passed.

## Repository snapshot

The public source is [OpenRSI-X Discussion 34](https://github.com/OpenRSI-Foundation/OpenRSI-X/discussions/34). Its exact body is retained in [the routing regression fixture](../../automation/tests/fixtures/science-discussion-34.json); the contract can be extracted with `automation.discussion_task.pipeline.contract_text`. No new Discussion or task repository was published by this test.
