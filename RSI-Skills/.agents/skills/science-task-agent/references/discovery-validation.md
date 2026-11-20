# Discovery package validation and review

## Shared package review

Use this checklist for the Generator final review and the independent task
review, together with the selected route's checks below. It is one set of
checks used at the existing review stages, not an additional review pass.
Trace evaluator control flow through reward writing and image operations through
the starting-state gate; static validation alone cannot establish those semantics.

- **Source fidelity:** exact source identity, question, assumptions, starting
  materials, deliverable, editable/prohibited scope, verification, feedback,
  resources and access match the confirmed proposal. Keep reported, estimated
  and reproduced results distinct. Apply repository/ref checks to actual sources.
- **Starting state:** image build/install/init operations and their generated,
  ignored and untracked files are covered by the same integrity gate used for
  candidates. The untouched starting state passes that gate. Solution only
  materializes the agreed initial candidate; it does not evaluate or write reward.
- **Candidate compute:** candidate-producing search, fitting or optimization stays
  in Work unless the contributor explicitly confirmed the full Judge-side
  exception and its cost, iteration and validation consequences.
- **Complete package:** every required evaluator/helper and literal `/tests/...`
  asset is included. Dependencies, interpreter/platform support and evaluator APIs
  have static evidence; build-only compatibility remains pending. Use a real
  Dockerfile or the exact approved image, not placeholders or invented runners.
  Large files use the native-format shards and matching readers specified in
  [construction Stage 7](discovery-build-stages.md#stage-7--generate-the-task).
- **Harness compatibility:** metadata, WORKDIR, identities, resources, network,
  timeouts, README commands, Compose and any sandbox/operator policy match the
  selected Harness. Preserve normal root Work unless an approved identity has
  compatible HOME and filesystem access. Use [Science resource policy](resource-policy.md)
  for budgets; hardware estimates are not measured performance.
- **Trust and isolation:** trusted policy stays outside candidate-controlled
  WORKDIR. Judge starts from the clean image and evaluates the frozen candidate;
  `/tests` ownership, modes and contents remain unchanged. Isolated launchers
  can import reviewed modules and access required public paths. Runtime installs
  and undeclared evaluator bundles are absent.
- **Outcomes:** trace a valid candidate, declared scientific/candidate nonpass,
  timeout, attributable candidate crash, infrastructure fault and incomplete
  evaluation. Each produces exactly the selected route's declared reward or no
  reward. A finite scalar cannot turn incomplete computation into success.
  Correct concrete parser crashes, misclassification and wrong-reward paths;
  exhaustive parser-totality or anti-cheat proofs are not required.
- **Feedback:** preserve the route's confirmed disclosure rules and actionable
  candidate diagnostics. Protect credentials and private evaluation material;
  a hidden-data match must not expose the matching row, ID, hash or content.
  Public self-checks, when present, are read-only, advisory and truthfully scoped;
  they need not duplicate the Judge and are not mandatory.
- **Handoff:** instructions are scannable and describe the scientific work and
  submission interface; README holds provenance, run/validation guidance and
  limitations without duplicating the implementation. All claimed checks have
  evidence; unrun build, hardware, evaluator and real-Agent checks remain pending.
  Do not require forge-resistant Work logs, attestation or unsupported trust
  services unless the confirmed task and Harness require and support them.

Discovery additionally applies [scientific implementation review](discovery-implementation.md#stage-9-independent-review)
and the Discovery final-review checklist below. It uses its initial candidate
and scientific priors rather than requiring an ML reference baseline.

## Layers 1–2

Run this skill's validator, not the sibling's, against an RSI-Harness with
public Judge, model-access and Judge model support (RSI-Harness `main` or
later); a Harness without it rejects `visibility`, `model_access` and
`judge_model`:

```bash
python3 <skill-dir>/scripts/validate_task.py /absolute/path/to/task \
  --harness-root /absolute/path/to/RSI-Harness \
  [--source-contract /absolute/path/to/original-contract.yaml]
```

The compiler step needs `harbor` and RSI-Harness importable: give a
`--harness-root` with a synced `.venv` (`uv sync --frozen` in it), which the
validator then uses, or run the validator with an interpreter that has both
installed. Either way `<harness-root>/src` comes first on `PYTHONPATH`, so
the given Harness is the one compiled, even with an interpreter from another
checkout's `.venv` that has its own `rsi_harness` installed. With a stock
`python3` and no `.venv` it fails with `HARNESS_COMPILE_FAILED`
(`No module named 'harbor'`).

The Science entrypoint selects the Discovery profile and invokes the shared
task-file check library plus its scientific checks. It does not invoke the General
validator. The route retains the finding replacements documented below for
rubric-runtime instructions and visibility.

### Replaced ML findings

Only these shared-library findings are removed, each because a science check below
replaces it:

| Shared-library finding | Public profile replacement |
| --- | --- |
| `TAXONOMY_INVALID` | re-emitted under the same code: `category = "Science"` with a non-empty discipline `subcategory` |
| `JUDGE_METADATA_INVALID` | re-emitted under the same code for verifier keys outside `gpus`, `visibility`, `model_access`, `judge_model`, `judge_model_effort`, `clean_image`, `max_submissions`; plus `PUBLIC_SCIENCE_JUDGE_FIELDS`, `JUDGE_MODEL_ACCESS_INVALID`, `JUDGE_MAX_SUBMISSIONS_INVALID`, `PUBLIC_SCIENCE_JUDGE_MODEL` and `PUBLIC_SCIENCE_CLEAN_IMAGE` |
| `INSTRUCTION_WORKSPACE_MISSING`, `INSTRUCTION_BASELINE_MISSING`, `INSTRUCTION_RESEARCH_LOOP_MISSING`, `INSTRUCTION_EDITABLE_SCOPE_MISSING`, `INSTRUCTION_FIXED_SCOPE_MISSING`, `INSTRUCTION_EVALUATION_MISSING`, `INSTRUCTION_BASELINE_INCOMPLETE` | the `INSTRUCTION_SCIENCE_*` section warnings for the headings in the science template; `INSTRUCTION_SUBMISSION_CHECKLIST_MISSING` stays the sibling's |

The public profile also requires `--score-direction maximize` in the README
(`README_SCORE_DIRECTION`).

### Public profile codes

**Model access.** The Judge calls a model only through `rsi-agent`. A task
that uses the library has it by construction. `PUBLIC_SCIENCE_JUDGE_MODEL`
is an error when a library release that reviews with `rsi-agent llm`
(version 5) has no `judge_model`, when `judge_model` is not a non-empty
string, or when `judge_model_effort` is not `minimal`, `low`, `medium`,
`high`, `xhigh`, `max` or `ultra` or comes without `judge_model`; it is a
warning when an older release declares `judge_model`, which it never uses.
The new-task authoring default is `gpt-6-astra` / `medium`; this syntax check
does not reject existing tasks using other declared models, migrate them, or
prove account access to the selected model.
A task with its own Judge gets
`PUBLIC_SCIENCE_RSI_AGENT_MISSING` unless some code under `tests/` calls
`rsi-agent exec` with `--prompt-file` and `--output` (a Python argv list, a
string constant or a shell command). In `[verifier.env]`,
`PUBLIC_SCIENCE_OBSOLETE_ENV` refuses the removed backend options
(`SCIENCE_REVIEW_BACKEND`, `SCIENCE_REVIEW_WORKERS`, `SCIENCE_CLI_SANDBOX`,
`SCIENCE_CONTEXT_BYTES`) and `PUBLIC_SCIENCE_MODEL_CREDENTIAL` refuses names
that look like model credentials or endpoints (`OPENAI_*`, `ANTHROPIC_*`,
`CODEX_*`, `CLAUDE_*`, `RSI_AGENT_*`, `*_API_KEY`, `*_BASE_URL`): they reach
only `rsi-agent`.

**Direct model calls.** `PUBLIC_SCIENCE_DIRECT_MODEL_CALL` scans the code
files under `tests/` (`*.py`, `*.sh`, and files with a shebang or the exec
bit; the library copy too) and refuses: imports of model SDKs (`openai`,
`anthropic`, `google.generativeai`, `google.genai`, `litellm`, `langchain*`,
`mistralai`, `cohere`, `ollama`) and HTTP clients (`requests`, `httpx`,
`aiohttp`, `urllib.request`, `http.client`, `urllib3`), since a no-network
Judge reaches only the model endpoints; an Agent CLI where it is executed:
a shell command, or the command argument (a string or a literal argv list)
of an exec-like Python call such as `subprocess.run`, `os.system` or
`os.execvp`. The CLIs are those of the Agents RSI-Harness supports today
(`codex`, `claude`, `qwen`, `kimi`, `opencode`, `zcode`, `pi`, and `agy`,
whose binary is `antigravity`) and of other common Agents (`gemini`,
`aider`, `goose`, `cursor-agent`, `openhands`),
named directly or by the npm or PyPI package a package runner starts.
It also refuses `curl` or `wget` to a model API path; a model provider host,
or a URL with a scheme to a model API path (`/v1/chat/completions`,
`/v1/responses`, `/v1/messages`, `/v1beta/models/` and the like); and the
Agents' key and endpoint variables (`OPENAI_API_KEY`, `OPENAI_BASE_URL`,
`CODEX_API_KEY`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`ANTHROPIC_BASE_URL`, `GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`,
`RSI_AGENT_API_KEY`, `RSI_AGENT_API_BASE_URL`) and
`RSI_AGENT_HOME`. Before it checks a command, the scan skips variable
assignments and wrapper commands (`env`, `command`, `exec`, `nohup`,
`timeout`, `nice`, `setsid`, `sudo`, `doas`, `su -c`, and the package runners
`npx`, `bunx`, `uvx`, `pipx run`, `pnpm dlx`, `yarn dlx`, `uv run`), and it
rescans the string of `sh -c`/`bash -c` as shell and of `python -c` as
Python; `python -m` with a model SDK is refused too. Agent names in ordinary
data (a list of species, telescopes or model names that no call executes)
are not findings. Warnings: `import socket`, an import whose module name is
computed, and a model API path without a scheme (for example a data path
such as `.../v1/models/...`). Markdown, JSON and YAML rule text is not
scanned, so rubric prose may name anything. The scan is best-effort: an
obfuscated import or a computed argv evades it. Task-author review of `tests/` and
the Harness back it: the Harness gives the Judge no credentials, and no
egress beyond the pinned model endpoints locally and on a cluster with a
`no-network` Agent (a cluster Judge with a `public` Agent has the site
network, governed by the site).

**Visibility.** The historical `public` validator profile now covers both Science
modes and reports `judge_visibility`. Hidden mode checks the exact three-file
public standards export and matching contract visibility. Missing, divergent or
additional exported files are errors. It requires `clean_image = true`. See
[Judge visibility](judge-visibility.md) for generation and runtime checks.

**`clean_image` in explicit public mode.** RSI-Harness reads `clean_image` only for a hidden Judge; a
public Judge always starts from the clean Work image and ignores it. The
public profile therefore accepts the key only where it cannot mislead:
`PUBLIC_SCIENCE_CLEAN_IMAGE` is an error for `clean_image = false` (it would
promise a Judge with the Agent's changes outside `WORKDIR`, which never runs)
and for a value that is not a boolean, and a warning for `clean_image = true`
(redundant, and an RSI-Harness from before the field fails to compile it, as
`HARNESS_COMPILE_FAILED`). Remove the key in public mode; retain explicit `true` in hidden mode.

**Sources.** `tests/sources.json` form only (content is the Stage 9
reviewer's): `PUBLIC_SCIENCE_SOURCES_MISSING`, `_SHAPE`, `_CITATION`,
`_UNRESOLVED`, `_DATA_FILE`, `_EMPTY`; warning `_VERSION` for a moving version.

**Structure.**

`PUBLIC_SCIENCE_*` errors cover the Judge fields, Verifier network and mode, a
`WORKDIR` other than `/` that does not overlap the Harness mount points, the
seven rule files under `tests/`, the forbidden legacy layout, strict JSON, the
rubric, review and integrity schema shapes, the six contract blocks, ID
closure across claims, requirements, rubrics, schema and `completion.rule`,
the `test.sh` entry, and the source-contract bytes. For the Judge library:
`PUBLIC_SCIENCE_JUDGE_LIBRARY` when `tests/science_judge.py` is missing, a
symlink, not byte-for-byte any released version listed in
`assets/science_judge_releases.json` (an edited copy), or a released version
marked `"accepted": false`; a copy of an older accepted release than
`assets/science_judge.py` is the warning `PUBLIC_SCIENCE_JUDGE_LIBRARY_RELEASE`,
and the rest of the checks then use that release's own `JudgeConfig` and rule
checks;
`PUBLIC_SCIENCE_JUDGE_ENTRY` when `test.sh` does not run
`exec python3 -I -B /tests/judge.py`, or `judge.py` does not build one
`JudgeConfig`, lacks the `sys.path` line naming `__file__` before the import,
or does not end with `if __name__ == "__main__": sys.exit(<library>.main(CONFIG))`;
`PUBLIC_SCIENCE_JUDGE_WORKDIR` when its `workdir` differs from
`[environment].workdir`; `PUBLIC_SCIENCE_CHECKER_MISSING` when a checker
script is not under `tests/`; `PUBLIC_SCIENCE_ROUTE_EXEC` when a route's or
checker's literal `argv` starts with `{root}` or `{script}`, a file in the
Judge's `noexec` `/tmp`, instead of an interpreter; `PUBLIC_SCIENCE_TIMEOUT_FORMULA` when a route or
checker timeout or a deadline is not a number (a literal or constant
arithmetic), or when they sum to `verifier.timeout_sec` or more;
`PUBLIC_SCIENCE_DEFAULTS` when `review_workers` is not a literal from 1 to
16 or `"all"` (more than `[environment].cpus` is a warning), or
`review_evidence_chars` is not from 1 to 600,000;
`PUBLIC_SCIENCE_UID_OVERLAP` when the route uid block from `route_uid_base`
overlaps `rsi-agent`'s Agent uids 61000 to 61015; `PUBLIC_SCIENCE_TIMEOUT_FORMULA`
also when `audit_seconds` or `review_seconds` is 11 or less;
`PUBLIC_SCIENCE_THREAD_ENV` when `thread_env` names a credential or
egress variable; `PUBLIC_SCIENCE_SCHEMA_KEYWORD` when a schema uses a keyword
outside the Judge's subset or `if`/`then` outside `allOf`; and
`PUBLIC_SCIENCE_JUDGE_RULES` when the library's own rule check would reject
the rule files at runtime. `PUBLIC_SCIENCE_JUDGE_USER` when
`[verifier].user`, or else the final stage's last Dockerfile `USER`, is not
root: the Harness's Verifier user is `[verifier].user`, else the image's
`USER`, else root; it is an error for a library release that needs root
(version 3) and a warning for one that confines routes with Landlock in a
Judge that is not root (version 4 and later; 9.4 and later fall back to user
namespaces).
`PUBLIC_SCIENCE_ISOLATION_OVERRIDE` when an `RSI_JUDGE_*` name appears in
`[environment.env]` or `[verifier.env]`, or `RSI_JUDGE_ISOLATION_FALLBACK`,
`RSI_JUDGE_NETNS` or `RSI_JUDGE_ALLOW_MISSING_LANDLOCK_SIGNAL` appears in the
Dockerfile or a file under `tests/` other than the library copy: only
RSI-Harness chooses the route isolation. `PUBLIC_SCIENCE_JUDGE_ENTRY` also covers a
`judge.py` that sets `rsi_agent`, `tests_dir`, `logs_dir`, `trajectory_dir` or
`tmp_dir`, or a `JudgeConfig` field the library does not have (such as the
removed `default_workers`, `default_context_bytes` or `model_schema_drop`).
Warnings: `PUBLIC_SCIENCE_JUDGE_LIBRARY_UNUSED` for a task without the
library, `PUBLIC_SCIENCE_NO_ROUTES` for `routes=()`,
`PUBLIC_SCIENCE_CANDIDATE_SEED` when no `COPY`, `ADD` or `RUN` of the
Dockerfile's final stage names `<WORKDIR>/candidate` (the Harness seeds Work's
`WORKDIR` from the image),
`PUBLIC_SCIENCE_PROMPT_SIZE` when the rule files inlined into every prompt
(`rubrics.json`, `reviewer.md`, `integrity.md`, `science-contract.yaml`) exceed
1 MiB (`rsi-agent` refuses a prompt above 4 MiB), and
`PUBLIC_SCIENCE_PLACEHOLDER` for a label left over from the science template
(other `<...>` text, such as notation, is not flagged). The summary line
reports the rubric count, the source entries (and how many are unresolved)
and `scientific_completion=not_evaluated`. Archived
RSI-Science packages report `PUBLIC_SCIENCE_LEGACY_LAYOUT` and related errors under
this profile; that is expected, since they use the removed supervisor's layout
and only the bundle checker reads them.

## Discovery final-review checks

Apply these with the shared package review above:

- one ID set closes across claims, requirements, `rubrics.json`, the review
  schema enum and N, and `completion.rule.all_of`;
- `evidence_policy` states every item listed in the science template,
  including the integrity precondition;
- a non-clear audit and every infrastructure error leave no `reward.json`,
  write `review-error.json` and exit 2; recompute failures are evidence;
- `verifier.timeout_sec` satisfies the template formula;
- `tests/` holds no secrets; `[verifier.env]` holds only overrides;
- `tests/science_judge.py` is a released version of the skill's Judge
  library, unchanged (the current one for a new task), and
  `tests/judge.py` holds only the task's `JudgeConfig`;
- the routes and domain checkers in `judge.py` are meaningful, not
  always-successful probes, and their limits fit the candidate and `/tmp`
  budget of the Judge ABI;
- checker evidence coverage has been checked against the contract and rubrics,
  following [Stage 9 checker evidence coverage](discovery-implementation.md#stage-9-independent-review):
  no necessary computation or reviewer evidence is missing, and advisory diagnostics or
  alternative proof routes have not become extra unconditional requirements;
- the Judge reads only `WORKDIR`, the frozen copy, `/tests`, `/opt/science`
  and `/logs/agent`, and writes only in `/logs/verifier` and `/tmp`;
- the Judge calls a model only through `rsi-agent`, no code under `tests/`
  names a model API, Agent CLI or credential, and the README lists the model
  boundary's residual risk;
- data hashes are re-verified against the manifest in the Judge;
- every external fact has a checked `tests/sources.json` entry;
- the starter is honest and claims no scientific completion;
- the README run command uses `--primary-reward reward`,
  `--score-direction maximize`; omit `--max-submissions` by default. The public
  science profile replaces the sibling's mandatory-cap check: an explicit cap,
  in the README or as the task's `max_submissions`, must be at least 2 (1 is
  one final judge, which `model_access` refuses), but an omitted cap is valid.
  Research and Judge time limits still apply.

## Layer 3

Use the [shared review protocol](../../harbor-task-agent/references/task-review-protocol.md)
with this checklist and the selected route's scientific checks.
[Construction Stage 9](discovery-build-stages.md#stage-9--independent-review-and-handoff) owns pass and correction limits.

## Execution handoff

As for every task, building the image and running the Judge are deferred to
the `harbor-task-validator` skill. Hand it the task together with
[science-execution-validation.md](science-execution-validation.md), which
adapts its seven steps to a public science Judge: the Judge-shaped container,
the stub `rsi-agent`, the required assertions and the end-to-end run. Static
or compile success is not runtime validation of any Judge property.

## Terminal-Bench rule disposition, science rows

The route dispositions are:

| Reference rule | Science disposition |
|---|---|
| Dockerfile must not copy solution/tests | Keep Judge implementation out of the image. Public mode mounts `tests/` at `/tests`; Benchmark does not export internal standards, fixtures or Judge code. |
| Required metadata/taxonomy | `Science` plus a meaningful discipline. |
