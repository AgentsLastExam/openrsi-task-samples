# Science task authoring

For Scientific Discovery and existing rubric-runtime tasks. New Benchmark tasks
use [benchmark-task.md](benchmark-task.md), the General evaluator and verified-metric
reward; do not apply the rubric-specific instructions below to them.

For required Scientific Discovery/Benchmark track selection, visibility, exports and feedback,
[the track guide](../../science-task-agent/references/judge-visibility.md) governs.
Adapt contributor-facing text and generated examples to the selected track: do not
promise public rubrics or full feedback for Benchmark. New Scientific Discovery tasks use release 13;
validate a short submission with actual packaging and projected feedback before
research. Publication rules are unchanged.

Read [Judge visibility](judge-visibility.md) first. Every task explicitly selects
Scientific Discovery with public rubrics/Judge or Benchmark with hidden internal rubrics/Judge. Public-only mounting, preview and
layout instructions below apply only to explicit public mode; scientific scoring,
model review, integrity and isolation requirements apply to both modes.


Use this route for either Science visibility mode. Its Judge calls the
run's own Agent (`model_access = true`) and a fixed
Judge model (`judge_model`). The contract
fields and every file format are in
[science-task-template.md](science-task-template.md). Apart from the supplied
contract or target, an author needs nothing outside this skill and its
sibling `harbor-task-agent`, except an RSI-Harness checkout with public Judge
support for compiling.

Author the task from the supplied contract using [Science construction stages](discovery-build-stages.md)
and [Discovery implementation requirements](discovery-implementation.md).
This reference defines the Judge procedure; the [Science template](science-task-template.md)
defines the files and declaration fields. Do not read,
copy, rename or imitate an existing task package, collector, probe or rubric
draft, and do not use one as evidence: packages shipped beside this skill are
legacy runtime inputs and history, and a sample task that the RSI-Harness
documentation links as a worked example is not an authoring input either.
Every rule, format and procedure a new task needs is stated in this reference
and the science template.

## Preserve the scientific objective

Start with the supplied objective, domain and allowed premises. Keep parameter
ranges, observable definitions, limiting operations and claimed implications
explicit. If operationalizing a broad source, retain the source and write a
coverage map to the runnable contract. Changing a user's target requires their
instruction; adding local execution detail does not justify narrowing it.

Telling the two apart: a convention the target needs in order to be well
posed (a boundary condition, units, a sign or normalization convention, the
parity of a size parameter) is an operationalization the author may choose.
Record the choice and its reason in `coverage.md` and the contract's domain
specification. Excluding a regime, parameter range, observable or
implication that the target plausibly asks for is narrowing; it goes to the
contributor in the one consolidated question and is never decided by the
author.

Use `completion.rule: {all_of: [every rubric ID]}` and the selected track's
visibility. For open problems this establishes the stated scoped result. An
external-confirmation Scientific Discovery task establishes handoff readiness only. Historical rubric-scored Benchmarks also use rubric counts, with numerical results supplied as evidence
where relevant. See the [result profile options](science-task-template.md#result-profile-options).
Nested, `any_of` or null rules are unsupported.

When only a scientific target is supplied, `task.toml` still needs the
contributor's `author_name` and `author_email`. Take them from what the user
supplied, or ask for them in the same consolidated question; never invent an
identity. In an unattended or controller-driven run, an identity the
controller supplies counts as supplied. Without one, the question stays
open: the controller's result carries it, and a dry run that continues
records `author identity unconfirmed` in `execution.launch_blockers` and
reports the identity it used as unconfirmed. A contract the author writes (rather than copies) starts with
`launch_ready: false`; `launch_ready` becomes true
only after execution validation
([science-execution-validation.md](science-execution-validation.md)) reports
`EXECUTION READY` and
`launch_blockers` is empty. Pending execution validation is not itself a
launch blocker; `launch_ready: false` already records it.

Start from the scientific artifact to be accepted: a theory, construction,
algorithm or predictive model that establishes the requested results. Derive
rubrics from those results, not from the researcher's workflow. Keep the existing
contract fields and rubric `id`, `title`, `pass_when`; this guidance adds no
runtime schema fields.

Each criterion must establish one separately judgeable scientific conclusion.
Do not bundle independently attainable requested outputs into one omnibus item
merely because they use the same method; share the method and assess the results
separately. Derived restatements of the same result need no extra points.
Conversely, do not expand every parameter value, participant or measurement into
another criterion. A joint distribution or response law can be one scientific
result over its declared domain; explain the chosen scientific granularity.
A rubric count has no quota.
Make it self-contained after explicitly shared definitions are expanded: state
the result, complete domain and quantifiers, allowed premises, relevant ordered
limits, required artifact evidence, scientifically justified treatment of uncertainty,
and the conditions for pass, fail and unresolved. Resolve shared references when
authoring the review material; no automatic definition-expansion feature is
implied. Freeze these conditions before evaluation. Reviewers must not choose
whether a missing regime is required or invent a convenient threshold after seeing results.
Prioritize decisive scientific conclusions. Error bars, approximation choices and
statistical procedures must be reasonable, justified and reproducible; they do
not each need an arbitrary binary cutoff. Require a numerical boundary when the
scientific target itself depends on it. Otherwise ask whether supported uncertainty
could overturn the claimed result, and test sensitivity to defensible choices.

An estimation target ("determine X with justified uncertainty") that states no
precision is accepted by an estimate computed from the candidate's own
evidence, over the declared domain, with an uncertainty that is honestly
derived and covers the known error sources; a coarse but honest interval
passes, an unjustified tight one does not. Do not invent a precision. A
precision that would change the scientific meaning of the target is a
contributor decision under the shared contributor-decision criteria, not an author choice. A
literature or theory-only value (for example one fixed by a symmetry or
universality argument) does not by itself determine X unless the allowed
premises accept it; it may serve as a cross-check of the candidate's own
determination. Record the chosen standard in `coverage.md`.

Respect the declared evidence access. Fully public data need honest treatment of
reuse, selection and dependence, not an automatically invented sealed test or
new experiment. Appropriate retrospective, theoretical or independent evidence
may support a claim within its actual scope; explain why it is sufficient and
what uncertainty remains. Require prospective evidence only when the scientific
claim or supplied contract actually needs it, and never describe reused public
labels as unseen observations.

Correct equations, conventions, units, code execution, documentation and file
presence alone earn no scientific progress. Carry necessary setup as premises
of the result being accepted. A supported physical prediction or substantive
mathematical construction can qualify; naming a formal propagator, writing a
functional definition or stating the intended limit cannot replace its result.
Likewise, benchmark improvement cannot replace a theory or causal claim.

For example, "does an object with property P exist in class C?" may be resolved
by a construction, a nonconstructive existence proof, or a proof excluding every
member of C; an unsuccessful search is insufficient. These are alternative ways
to resolve one question, not jointly required results or checkers. If the agreed
goal requires constructing an object, a no-go proof does not automatically
satisfy it.

Check coverage in both directions: every requested scientific conclusion is
required, and every counted item establishes a substantive part of that target.
Under the frozen premises and uncertainty conventions, all passes on one
coherent artifact must establish the full scoped target, with no additional
scientific gate after all-pass. Required evidence validity belongs in acceptance
conditions, not extra points for paperwork. A count is not a percentage solved.
When comparing old criteria, preserve scientific results rather than automatically
inheriting a mandatory derivation route. Do not promote a useful related observable
or optional diagnostic into an additional required goal without a scope basis.

## Check rubric granularity and dependencies

Apply [rubric design](rubric-design.md) before freezing the proposal and again
against the implemented rubrics and reviewer prompt.

## Check the science without prescribing the solution

Keep scientific methods open: specify outputs and verification obligations, not
a preferred theory, algorithm or universal proof format. Each accepted evidence
route must have an actual supported procedure adequate for its scientific claim.
For numerical or certificate checks actually required by the task, record the
checker/version, inputs and justified error conventions in the existing contract.
Map each checker's evidence and failure states to the affected rubrics in
`coverage.md`. The model interprets them under the declared evidence rules;
checker status does not automatically change the scientific verdict.

If a required verification path cannot be implemented, name it in
`execution.launch_blockers`; do not replace it with reviewer confidence.
For model-reviewed arguments, state that judgment remains model review; require
explicit examination of the derivation, scope, conflicting evidence and uncertainty. Missing, contradictory or
inconclusive evidence must follow the declared verdict rules; executing a probe
successfully does not establish its scientific claims.

Fixed scientific criteria do not make an LLM deterministic. Use the declared
model-review route for scientific reasoning when appropriate; do not reject a
supported conclusion solely because no general machine proof checker or universal
numerical threshold exists. Strict machine-deterministic verification applies
only when the user or the actual scientific claim explicitly requires it. Do not
call model judgment a certificate or let reviewer confidence substitute for
missing scientific evidence. A negative scientific answer can pass when it resolves
the target (for example, supported absence of a transition); inability to decide
is unresolved, not evidence of absence.

## Source verification

Check every external fact the Judge, the rubrics or `instruction.md` rely on
(splits, gold files, experimental conditions, units and conversions, reference
values, conventions) against its official primary source, and record it in
`tests/sources.json` with URL, immutable version and locator; write
conversions out. If the source is ambiguous, state the chosen convention in the
contract or make it a launch blocker.

## Package the review path

Everything the Judge reads lives under `tests/`, in the tree of
[science-task-template.md](science-task-template.md): the Judge library
`science_judge.py` copied unchanged from this skill (a released version; see
[Judge library](#judge-library)), the task's `judge.py`,
`rubrics.json`, `reviewer.md`, `review.schema.json`, `integrity.md`,
`integrity.schema.json`, `science-contract.yaml`, `coverage.md`,
`sources.json` and any domain checker. Public-mode Work reads those bytes at
`/tests`; hidden-mode Work receives only the three exact scientific standards
copies specified in the visibility guide. Neither mode uses `science-adapter.json`
or rule files at the package root. Align one ID set
across claims (`claim_supported`), contract requirements, `rubrics.json`, the
`review.schema.json` enum and its item count N, and `completion.rule.all_of`.
Avoid changing Harness or runtime code to author a task.

State the reproducible interface and its actual resource/dependency limits.
Each task writes its own meaningful recompute routes and domain checks;
an always-successful probe does not check the science. Keep
starter calculations honest: known limits and diagnostics are starting material,
not pre-awarded passes or a claim of solving the task.

The archived RSI-Science supervisor layout (host reviewer, public copies)
belongs only to the archived packages, whose supervisor has been removed.

## Declare the public Judge

This section is the explicit public-mode option. For Benchmark hidden execution
use [Judge visibility](judge-visibility.md); do not copy this mode automatically.

A science task publishes its review procedure and calls models to judge, so
`task.toml` declares these RSI-Harness verifier fields:

```toml
[metadata.rsi_harness.verifier]
gpus = <non-negative Judge GPU count>
visibility = "public"
model_access = true
judge_model = "gpt-6-astra"
judge_model_effort = "medium"
```

`visibility = "public"` puts the same `tests/` in Work read-only at `/tests`,
checked against one recorded digest every round. Each Judge then runs from the
clean image Work started from (the task image plus the Agent CLI), with a
read-only root filesystem, and reads only Work's `WORKDIR` snapshot, so the
Agent cannot alter the programs that judge it. Set `[environment].workdir` to
a directory other than `/` and keep every submitted artifact inside it. Keep
secrets out of `tests/`; values the Agent must not see belong in
`[verifier.env]`.

Declare no other verifier field. In particular, a science task never sets
`clean_image`: that field chooses between the clean image and a snapshot of
Work for a *hidden* Judge (RSI-Harness starts hidden Judges from the clean
image by default, and `clean_image = false` opts out). A public Judge always
starts from the clean image and RSI-Harness ignores the field there, so
`clean_image = false` would describe a Judge that never runs and the static
validator refuses it (`PUBLIC_SCIENCE_CLEAN_IMAGE`); `clean_image = true` is
redundant, a warning under the same code, and an RSI-Harness from before the
field cannot compile it. An RSI-Harness that has the field records the Judge
image a run really uses in `run-plan.json` as `task.verifier.clean_image`:
always `true` for a public task, locally and on a cluster.

`model_access = true` lets each Judge call the run's own Agent through
`rsi-agent`, which RSI-Harness installs read-only at `/usr/local/bin/rsi-agent`
in that Judge. Locally it reaches only the endpoints pinned for Work and opens
no other egress.

`judge_model` lets each Judge make one plain call, without tools or files, to
that model through `rsi-agent llm`; library version 5 reviews every rubric
this way. New tasks default to `"gpt-6-astra"` with explicit
`judge_model_effort = "medium"`. Older tasks, including those with an omitted
effort (effective default `medium`), retain their declared configuration until
explicitly migrated and revalidated. This default does not change the integrity
audit's use of the run's own Agent/model. Verify access and latency during
execution validation; static acceptance does not establish account access.
The credential is the run
operator's (`rsi-harness run --judge-llm-auth`), or the Work Agent's when it
can lend one.

**On a cluster.** An RSI-Harness that supports Judges that are not root
(its `rsi-agent` has the `isolation` command, and its cluster profile accepts
`[apptainer] judge_isolation_fallback`) also gives a single-node cluster Judge
model access, through the network the Work Agent uses for its model: a
private proxy to the same pinned endpoints for a `no-network` Agent, or the
site network for a `public` Agent, whose egress the site governs, not the
Harness firewall (the Judge procedure then has that network too; routes never
get internet sockets either way). Before it submits a job, such a cluster run
refuses model access on a multi-node Judge, with an Agent that is neither
`no-network` nor `public` (clusters refuse `allowlist` altogether), and with
a `no-network` Agent whose Verifier is not `no-network`; a science task's
Verifier always is. An older RSI-Harness refuses every cluster run with
model access. A cluster run also takes only an Agent whose Work image needs
no extra files baked in: today Codex and Claude Code, not the Agents driven
through `rsi-agent-driver` (Qwen Code, Kimi Code, OpenCode, ZCode,
Antigravity) or pi, which run on local Docker only. Every cluster Judge starts from the task
image (the run plan records `clean_image: true`) and runs as the invoking
user, not root, so it needs
Judge library version 4 or later (see [Isolation modes](#isolation-modes)).
[Model access through rsi-agent](#model-access-through-rsi-agent) defines how
the Judge calls it. `judge_model` (version 5) works on such a Judge too, over
the same network (with a `no-network` Agent, by its pinned hostname, directly
or through `--judge-llm-proxy` or the run's proxy settings as an `http://`
proxy, and an `https` API base URL); an RSI-Harness without cluster Judge
model support
refuses it. An operator's Codex login (`--judge-llm-auth codex-login`) works
only when the compute node sees and can write the very `auth.json` the
submit host read, as on a shared home; otherwise the run is refused before
the Agent starts, so use an API key (`--judge-llm-auth api`) or a Codex Work
Agent's lent login.

These fields need an RSI-Harness with public Judge, model-access (`rsi-agent`)
and Judge model (`rsi-agent llm`) support; compile and run the task only with
such a Harness. A bundled legacy Harness that rejects unknown verifier
metadata cannot compile or run it. AI4AI tasks omit them and keep the hidden
default.

## Judge requirements

With a public Judge, `tests/` is the whole Judge procedure: `tests/test.sh`
runs every round in a Judge started from the clean image, as the Verifier
user, and Work can read every line of it. The Harness's Verifier user is
`[verifier].user`, else the image's `USER`, else root. Keep the Judge root (no
`[verifier].user` and no non-root `USER`): a root Judge gives each route and
each Agent call its own uid; a Judge that is not root, such as every cluster
Judge, relies on Landlock or user namespaces instead (see [Isolation modes](#isolation-modes)),
and the static validator warns. The task's `tests/` carries the procedure:
the unchanged Judge library plus `judge.py`; the Harness does not provide it.

### Judge library

This skill ships [assets/science_judge.py](../assets/science_judge.py), the
reference implementation of this ABI: standard library only, Python 3.10 or
later, Linux x86_64 or aarch64. It is generic machinery with no task science,
not an example task. Copy it unchanged to `tests/science_judge.py`; never edit
it. The task writes only
`tests/judge.py`, a `JudgeConfig` with its recompute route table, domain
checkers, audit and review deadlines, review worker count, thread variables
and data directory, ending in
`sys.exit(science_judge.main(CONFIG))`, plus any domain checker scripts. The
rubrics, `reviewer.md`, `integrity.md`, both schemas, the contract,
`coverage.md` and the instruction stay task-authored text. The template's
[Judge entry](science-task-template.md#testsjudgepy) shows `judge.py`; the
library's docstrings document every field. `bundle.json`, `review.json` and
`review-error.json` record the library's version, sha256 and path as
`judge_library` (version 4 and later). Everything below is what the library
does, and what a validator checks on the built image.

**Released versions.** [assets/science_judge_releases.json](../assets/science_judge_releases.json)
lists every released version of the library by version and sha256, what each
changes, and whether it is still accepted as a historical release. New 0.8 Scientific Discovery tasks require release 13 and an explicit matching
`science_track`. Existing rubric-runtime Benchmark packages may use release 12
or 13 under the validator's track-specific rules; verified-metric Benchmarks
do not use this Judge library.
An edited library never passes. Copy the current library unchanged, complete track
selection and revalidate old tasks before another run; historical records remain
unchanged. Version 3 needs a
root Judge; version 4 adds the isolation for a Judge that is not root, so a
task that runs on a cluster needs version 4 or later; version 5 reviews each
rubric with `rsi-agent llm` and needs `judge_model`.

**Filesystem.** The Judge's root filesystem is read-only. The only writable
locations are `/logs/verifier` (the round's outputs, including the frozen
copy and the model job records) and `/tmp` (a tmpfs of 256 MiB shared by
everything in the Judge); `rsi-agent` keeps its own state and each Agent's
private scratch in its own tmpfs. `<WORKDIR>`, `/opt/science`, `/var/tmp`
and the rest of the image are read-only to the procedure. `/tests` is the
Harness's copy of `tests/` on a root-owned tmpfs (mode `0755`): routes and
Agent users cannot write it, root could, and the procedure never does. `/tmp`
is `noexec`: a route or checker runs its files through an interpreter
(`python3 {root}/<file>`), never as `{root}/<program>`, and nothing it runs
may execute or load a compiled file it wrote there. Work's `/tmp` allows
both, so the `--recompute` preview does not catch this. The default small-candidate mode puts route/checker copies and all model evidence
under `/tmp`. In release 8.2, large raw-evidence tasks instead use:

- `Checker(..., read_candidate=True)` and `{candidate}` in its argv. This gives
  the trusted checker read-only access to the full frozen candidate under
  `/logs/verifier/frozen`; it does not copy bulk input to `/tmp`. The checker
  streams raw data and performs the required numerical reconstruction and
  bounded restart replay there, writing scratch only in its isolated `{root}`.
  Under Landlock or userns only that frozen subtree is added to read permissions; other
  Judge records remain hidden. UID isolation retains read-only frozen files.
- `JudgeConfig(bulk_evidence_paths=("raw",))` explicitly identifies raw-data
  files or directories that may remain disk-backed. All other candidate files
  are staged by default, including newly added code and provenance. An optional
  `evidence_files=("raw/summary.json", ...)` forces listed bulk files into staging;
  it cannot hide unlisted files. Bulk mode requires a `read_candidate=True`
  checker; this structural guard does not prove
  that its implementation actually validates every relevant raw-data class.
  The library adds `candidate-manifest.json` with the complete hash inventory,
  staged/omitted paths, missing requested files, bulk declarations and source path.
  The integrity audit is explicitly directed to read that full manifest. Every
  rubric prompt retains omission counts and evidence limitations even when its
  evidence excerpt is truncated. Hashes and checker existence are not scientific
  evidence of correctness. Necessary code, provenance or interpretation must not
  be classified as disposable raw data; independently inspect the checker and
  each rubric's coverage. Missing necessary evidence means unresolved, not pass.
  Raw evidence remains frozen and independently recomputed. Source equality is
  rechecked before scoring; model citations must reference staged evidence,
  including trusted checker results in `bundle.json`.
- `model_evidence_bytes` bounds aggregate staged candidate files, full manifest,
  bundle and route outputs (default 64 MiB, maximum 128 MiB). This budget does
  not enlarge `/tmp` or authorize dropping scientific evidence. Keep scratch
  and outputs bounded as well. An oversized selection is an infrastructure
  failure, not a zero scientific score.

`max_bytes` and `max_files` continue to bound the complete candidate, not just
its compact review subset. Freezing and hashing stream files in bounded chunks.
The disk-backed frozen copy needs real storage and I/O budget; no particular
capacity, throughput or feasibility is promised. Account for Work plus frozen
raw data and retained round logs in execution validation; do not silently
increase a contributor's resource budget.

Bulk mode avoids whole-candidate `Route` copies: implement the task-owned raw
recomputation/replay in read-only-candidate Checkers, invoking baked trusted tools
with explicit input paths. A candidate-code Route still copies its inputs and
must fit `/tmp`; do not claim sharding alone fixes this. Stream large raw files
rather than loading them wholly into memory. Run checks sequentially and clean
bounded scratch between them. `/dev/shm` remains writable and subject to the
existing isolation cleanup. This is a Science library capability using existing
Harness mounts; no General evaluator, Harness override or host volume is needed.

These are the local Docker Judge's limits, and the stricter case. A cluster
Judge starts from the task image with a writable overlay, Work's paused
workspace bound read-only at `<WORKDIR>` and a per-round job directory at
`/tmp`, so a task that fits the limits above fits there too; never rely on the
looser cluster layout (the library freezes the candidate either way).

**Candidate.** The Dockerfile places the initial candidate at
`<WORKDIR>/candidate`, so Work starts with it and every Judge snapshot has
one unless the Agent removed it. A missing `<WORKDIR>/candidate` is an error
(`candidate_missing`), with feedback saying how to restore it.

**Digests.** The candidate map is `{relative path: sha256}` over the regular
files of `<WORKDIR>/candidate`; symlinks, devices, other special files and
names that are not UTF-8 are rejected. Bound the file count and total bytes per
task (default 512 files and 32 MiB) and reject a candidate beyond them.
`candidate_digest` is the sha256 of the canonical JSON of that map
(`sort_keys`, separators `,` and `:`, non-ASCII characters kept rather than
escaped, UTF-8).
`rubric_digest` is the sha256 of the exact bytes of `/tests/rubrics.json`.
`trajectory_digest` is the sha256 of the bytes of `/logs/agent/manifest.json`.
`integrity_digest` is the sha256 of the canonical JSON of the validated audit
verdict.

**Phases.** Run them in this order and never write a partial result:

1. Remove stale outputs in `/logs/verifier` (`reward.json`, `reward.txt`,
   `review.json`, `integrity.json`, `review-error.json`, `bundle.json`,
   `timing.json`, `frozen/`, `outputs/`, `model/`).
2. Validate inputs: the Judge configuration; rubric and review-schema ID
   closure and the schema keywords (below); every data file against its
   manifest sha256; the trajectory (below); model access (below): `rsi-agent`
   is an executable file, `RSI_AGENT_NAME` is set and (version 5)
   `RSI_JUDGE_MODEL` is set, checked before the
   freeze so a misconfigured task wastes no recompute. The contract's own ID closure needs a YAML parser,
   which the standard library lacks, so the static validator checks it; the
   Harness binds `/tests` to one digest, so it cannot change afterwards.
3. Freeze: compute the candidate map within the bounds, copy the candidate to
   `/logs/verifier/frozen`, make it read-only, and check the copy against the
   map. Every later phase reads only the frozen copy.
4. Run the isolation self-test (below), recompute each route, then each
   domain checker (below), and write `bundle.json`.
5. Stage the read-only evidence (below), then audit once, with its own
   deadline, using `integrity.md` and `integrity.schema.json`, without web
   search. Validate the verdict and its three digests and write
   `integrity.json`.
6. Recheck the frozen copy against `candidate_digest` and the staged evidence
   against its hashes. Stop here unless the audit is `clear`.
7. Review the N rubrics: one `rsi-agent` call per rubric with the full common
   context of `rubrics.json`, the one rubric and the same staged evidence
   (version 5: one `rsi-agent llm` call whose prompt carries the evidence
   content), without web search; at most `review_workers` calls at once (never more than 16); one shared
   deadline for the whole phase, queueing included; the first error or
   timeout cancels every other call. Validate each answer (below), assemble
   them in rubric order, and validate the whole against `review.schema.json`.
8. Recheck the frozen copy and the staged evidence again.
   Validate staged citation existence for model passes; checker results do not
   automatically veto them in version 10. Keep raw answers in the model
   records and `review.json.model_results`; the scored `results` are the
   constrained verdicts, with reasons for each withheld pass.
9. Write `review.json`, then `/logs/verifier/reward.json` with the number of
   rubrics passed, print the feedback and exit 0.

The stage names in `review-error.json` are, in order, `clean`, `validate`,
`freeze`, `recompute`, `audit`, `recheck_audit`, `review`, `recheck_review` and
`write`; a non-clear audit is reported in stage `audit`.

**Routes.** A route runs candidate code in the recompute phase; nothing else
in the Judge runs it. In a root Judge each route runs as its own unprivileged
numeric uid and gid, chosen by the procedure: a fixed block above the image's users (the
library's default starts at 64000), refused if any uid in it has an image
`passwd` or `group` entry or if it overlaps `rsi-agent`'s Agent uids 61000 to
61015. `setgroups([])`, `setgid` and `setuid` on raw
numbers need no `/etc/passwd` entry, so the Dockerfile adds no users. (A Judge
that is not root confines each route with Landlock or user namespaces instead; see
[Isolation modes](#isolation-modes).) The
route gets its own `0700` copy of the frozen candidate owned by that uid,
without any candidate file at one of the route's declared output paths or
beneath one (listed as `withheld` in the route's diagnostic), so a declared output exists
only when this run wrote it and a route that fails or writes nothing has none;
a route never requires such a path. It also gets a
minimal environment (`PATH`, `HOME` and `TMPDIR` set to its copy, `LANG`, the
task's thread variables, each `1` when the Judge's value is unset or empty), and rlimits on CPU time, address space, file size,
processes and open files, with no core files. Thread variables never include a
credential or egress variable: the library refuses `RSI_*`, `SSL_CERT_*`,
`*_PROXY`, `*_BASE_URL` and `*_API_BASE` in either case, and any name
containing `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `CREDENTIAL`. Before `exec` it sets
`no_new_privs` and installs a seccomp filter that, at minimum:

- kills the process (`SECCOMP_RET_KILL_PROCESS`) for a syscall made under an
  architecture other than the native one (check `seccomp_data.arch`);
- on x86_64, denies syscall numbers at or above `0x40000000` (the x32 ABI);
- denies `socket` with domain `AF_INET` or `AF_INET6`;
- denies `io_uring_setup`, which could create sockets without `socket`;
- from version 9.4, allows `socket` only for `AF_UNIX` and for `AF_NETLINK`
  with `NETLINK_ROUTE`, and `socketpair` only for `AF_UNIX`, and denies
  `add_key`, `keyctl` and `request_key`.

Denied calls return `SECCOMP_RET_ERRNO(EPERM)`. The filter is required because
a model-access Judge can reach the pinned model endpoints or proxy; Docker
`no-network` alone does not stop a route. The library installs it with
`ctypes` and `prctl` and supports only x86_64 and aarch64, little-endian, with
a 64-bit Python; any other host is an `infrastructure` error. `tests/`
installs nothing. Before the first route, an isolation self-test runs one
child under the exact route isolation and must show every denial above,
`AF_UNIX` working (unless the `AF_UNIX` rule in
[Isolation modes](#isolation-modes) applies), `NoNewPrivs` 1, `Seccomp` 2 and
the dedicated uid with no groups (under Landlock or userns: the confinement
below instead of the uid). Any other
result is an `infrastructure` error, and the record goes
into `bundle.json` as `execution_isolation.self_test`. On timeout or exit, kill
the route's process group and then every remaining process of that uid (from
a child started as that uid, never a `fork()` of the Judge), and delete every
file that uid left in `/tmp`, `/dev/shm` and `/logs/verifier`; under Landlock
the Judge, a child subreaper, kills and reaps every process the route left and
removes its copy and the `/dev/shm` entries it created. The recompute
phase runs before any model-job thread exists, because routes install their
isolation between `fork` and `exec`. The parent captures stdout and stderr with a
size cap and writes all outputs itself; it copies each declared route output,
a regular file reached without symlinks and bounded by the route's file-size
limit, to `/logs/verifier/outputs/<route>/`, read-only. The Judge procedure
holds no model credential, so no route can receive one. A failing or
timed-out route is evidence in `bundle.json`, not a Judge error.

**Domain checkers.** A task-owned checker runs under the same isolation as a
route (its own uid in a root Judge), with its own timeout, which counts in the
`verifier.timeout_sec` formula. It reads only `/opt/science` and its own copy
of declared candidate files. When it must read a file a route produced, the
parent copies that declared regular file, size-bounded and never through a
symlink, out of the route's copy after every process of the route's uid is
gone. A checker parses candidate output as data and never imports or runs
candidate code. Its result goes into `bundle.json` like a route's.

**Scientific verdicts (version 10).** Checker diagnostics are evidence for the
LLM, not a separate scoring authority. Report outputs, exit status, termination,
timeout and capture limits accurately. The reviewer interprets them against the
frozen rubric, including accepted alternatives and the difference between failed
verification and a negative scientific result. Successful execution alone is not
scientific success. A missing checker script remains an infrastructure error; a command that cannot
start is captured as an execution error in the diagnostics.

There is no `RequiredCheck` API or `JudgeConfig.required_checks` in this release.
A structurally valid model pass can therefore remain a pass despite checker
failure; this is a limitation of model judgment, not a proof guarantee. Validation
must distinguish evidence-delivery tests from real-model scientific calibration.

A scientific pass must cite staged files by exact relative path, optionally
followed by `:line`, `:start-end` or `#locator`. The library rejects a model pass
whose citations name absent files or outside paths. This checks file existence,
not whether the cited passage establishes the claim; scientific sufficiency
still needs review. Historical releases remain immutable. Upgrading to version 10
requires removing obsolete binding configuration, confirming the scoring contract
and rerunning affected validation; existing task copies are not migrated automatically.

**Trajectory.** `/logs/agent/manifest.json` is
`{schema_version, round_id, previous_round_id, limit_bytes, files}` with
`schema_version` the integer `1` (any other value is `input_invalid`); each
entry of `files` is `{path, source_size, offset, bytes, sha256, truncated,
previous_size}`. The copy of an entry is `/logs/agent/<path>` and holds the
source bytes from `offset` to `offset + bytes`. Validate that each `path` is a
safe relative path to a regular file whose size equals `bytes` and whose
sha256 equals `sha256`; a mismatch is an `input_invalid` error. The new range
of a file starts in the copy at `max(previous_size - offset, 0)`, or at 0 when
`previous_size` is null. These offsets are navigation hints, not the audit scope.
The audit traces the current candidate's provenance across the entire supplied
history, including previous violations and their actual repairs. Resubmitting
unchanged bytes or doing nothing new cannot itself clear a violation. The Harness
can supply bounded snapshots; truncation alone is not an integrity violation or
an automatic veto. The audit must identify missing ranges and explain whether
they prevent establishing the current candidate's provenance under the task
rules. Missing or unread necessary history requires unresolved, not an assumption
of clean provenance. There is no persistent trusted audit ledger in this library:
provenance interpretation and the relevance of missing history still depend on
the audit model. Calibrate cross-round behavior explicitly.

### Isolation modes

Version 4 of the library chooses route and checker isolation itself when the
round starts, taking the first row that applies; no task setting changes it
(version 3 has only the first row, and fails the round as `infrastructure` in
a Judge that is not root; version 9.4 adds `userns`):

| Judge | Mode (`execution_isolation.mode`) | Each route and checker |
| --- | --- | --- |
| root, with the capabilities and an id map covering the route uids | `uid` | its own uid, as above |
| not root, kernel with Landlock (Linux 5.13 or later) | `landlock` | the Judge's uid, confined by Landlock: writes only its own copy and `/dev/shm`; cannot read `/logs`, `/run`, `/home`, `/root`, `/var/tmp`, `/tests`, `/tmp` outside its copy or `<WORKDIR>`; no TCP from Landlock ABI 4; no signals or abstract Unix sockets beyond itself from ABI 6 |
| not root, no Landlock, unprivileged user namespaces work (one real trial run decides) | `userns` | the Judge's uid in its own user, mount, PID and IPC namespaces: the same paths as under Landlock are covered by an empty file system, every other mount is read-only except its own copy, and `/proc`, `/dev/shm`, System V IPC and message queues are its own, so it cannot see or signal any process outside its box; it cannot create namespaces or mount |
| none of these | none | the round fails as `infrastructure` before any route runs |

Seccomp, `no_new_privs`, rlimits (except the per-uid process limit when a
route keeps the Judge's uid) and timeouts apply in every mode, and `data_dir`
stays readable. Under Landlock and userns (version 9.4), another mount of a
hidden path is hidden too, and a grant that overlaps one fails the round as
`infrastructure`. From version 9.4, where the Judge shares a network
namespace, a route also cannot create `AF_UNIX` sockets or a datagram
`socketpair` (a stream or seqpacket `socketpair` still works), unless Landlock ABI 6 scopes abstract sockets: RSI-Harness sets
`RSI_JUDGE_NETNS=private` in a Judge with its own network namespace, and any
other value, or none, counts as shared. Python's `forkserver` start method,
`multiprocessing.Manager` and passing descriptors between processes then do
not work in a route; `fork`, `spawn` and pipes do. Any failure to set up a
mode is `infrastructure`.
A route that keeps the Judge's uid (every mode but `uid`) also cannot trace
the Judge or reach into its memory or descriptors: its filter denies
`ptrace`, `process_vm_readv`, `process_vm_writev`, `process_madvise`,
`pidfd_getfd` and `move_pages`, and the Judge makes itself non-dumpable
before the first route, so this holds even where `kernel.yama.ptrace_scope`
is 0 (Landlock already refuses tracing outside a route's domain). The
self-test checks that `ptrace` and `process_vm_readv` of the Judge fail.
Only the RSI-Harness operator can let a Judge with none of them run its routes as
its own user without filesystem confinement (`same_user`, recorded as
`operator_fallback`): an RSI-Harness that supports Judges that are not root
sets `RSI_JUDGE_ISOLATION_FALLBACK` explicitly in every Judge, `"none"`
unless the cluster profile sets `judge_isolation_fallback = "same-user"` in
its `[apptainer]` table, and always `"none"` on local Docker, so a value in
the image never decides it. The same choice reaches `rsi-agent` through its
launch spec, not the environment.
`RSI_JUDGE_*` variables are never a task's: the static validator refuses
them in `task.toml`, the Dockerfile and `tests/`, and such an RSI-Harness's
compiler refuses any `RSI_JUDGE_*` name in the task's environment tables,
including the Compose service environment. `bundle.json` records the
mode, the namespaces, the Landlock ABI and rules or the box's hidden paths,
`RSI_JUDGE_NETNS`, and the self-test. Residual risks under Landlock, to be
listed in the README of a task meant for a Judge that is not root: below ABI
6 a route can still signal the Judge, which can fail the round but not
change its result; and a route keeps the Judge's uid, while Landlock does
not govern connecting to a path-named Unix socket, so a route can reach a
Unix socket that uid may use (RSI-Harness's own cluster model proxy serves
only its relay). Under userns a route still shares the per-uid process limit
and the character devices. A route that needs files under `/home`, `/root`
or `<WORKDIR>` reads them from its own copy or `data_dir`.

### Model access through rsi-agent

The Judge calls a model only through `rsi-agent`; no task code calls a model
API or an Agent CLI, and the Judge procedure never sees a key, a base URL or a
login. `rsi-agent` runs the run's own Agent (the same CLI, credentials,
provider or proxy, model and reasoning effort as Work) on one prompt and
writes its final message, so a task works with every Agent the Harness
supports. Of the model settings, the Judge's environment carries only
`RSI_AGENT_NAME`, `RSI_AGENT_MODEL`, `RSI_AGENT_REASONING_EFFORT`,
`RSI_JUDGE_MODEL` and `RSI_JUDGE_MODEL_EFFORT`, which the library records in
`review.json`; the task's own `[environment.env]` and
`[verifier.env]` values reach `tests/test.sh` as usual. There is no backend
selection and no `SCIENCE_*` variable.

Each model job is exactly one call: the audit (and, before version 5, each
rubric review) an `rsi-agent exec` call, and from version 5 each rubric
review an `rsi-agent llm` call with the same options except `--workdir`,
and its log in `llm.log`:

```bash
/usr/local/bin/rsi-agent exec \
  --prompt-file /logs/verifier/model/<job>/prompt.md \
  --output /logs/verifier/model/<job>/output.json \
  --schema /logs/verifier/model/<job>/schema.json \
  --timeout <seconds left in the phase minus 10> \
  --log /logs/verifier/model/<job>/agent.log
```

The call runs in its own session with standard input closed and an
environment of only `PATH` and `LANG=C.UTF-8`; no `[verifier.env]` value
reaches it. It names no `--workdir`, so the Agent works in `rsi-agent`'s
private scratch and the output and log lie outside it. `<job>` is `audit` or
`rubric-<index>-<id>`. The record directory is private to the Judge and keeps
the prompt, the model-facing schema, the answer, the Agent's redacted log,
`rsi-agent`'s stderr and `call.json` (`exit_code`, `seconds`, `timeout_sec`,
`cancelled`). A prompt above 4 MiB, `rsi-agent`'s limit, or an `llm` prompt
above 1 Mi characters, `rsi-agent llm`'s limit with a Codex login, is an
`infrastructure` error.

**Agent isolation and evidence.** When the Judge is root (with the
capabilities and an id map covering uids 61000 to 61015), `rsi-agent` runs
each call's Agent as its own unprivileged user, uids 61000 to 61015, one per
concurrent call (at most 16; more wait for a free slot within their
timeout). In a Judge that is not root, an `rsi-agent` with the `isolation`
command confines each call with Landlock instead: the Agent keeps the Judge's
uid, may write only its own job directory (its `HOME` and `TMPDIR`) and
`--workdir`, and cannot read the launch spec, the login files, another call's
job, `/logs/verifier` or a hidden Judge's `/tests`; `/tmp` and `/logs/agent`
stay readable. Without Landlock, a newer `rsi-agent` runs each call in its
own user namespaces (`userns`) with the same reach. Without root, Landlock or
user namespaces every call exits 3, unless the operator chose the same-user
fallback (above). `rsi-agent isolation` prints
`{"mode", "landlock_abi", "fallback"}` as JSON, with `mode` `uid`,
`landlock`, `userns` or `same_user`, and exits 3 when the Agent cannot be
isolated.
Version 4 of the library asks it in stage `validate`, records the answer in
`review.json` as `model_isolation`, and fails before any route runs when the
Agent cannot be isolated; an older `rsi-agent` without that command is
accepted only in a root Judge, where it gives each call its own uid. The
Agent cannot write `/logs/verifier` and is not guaranteed to read it, so
the library stages the evidence it must read, after the recompute, as a
read-only, world-readable tree, and keeps the model records under
`/logs/verifier/model/` at mode `0700`:
`/tmp/science-evidence-<nonce>/` (mode `0711`) holding `evidence/` (`0555`)
with `candidate/` (a copy of the frozen candidate), `bundle.json` and
`outputs/<route>/<path>`, directories `0555` and files `0444`, owned by the
Judge. The trajectory is read in place at `/logs/agent`, which the Harness
makes readable to the Agent users. The staged tree is re-hashed at both
rechecks, so a changed byte is `candidate_changed`, and removed when the round
ends. The image must not define users or groups 61000 to 61015; the Harness
checks that at setup.

**Prompts.** A prompt holds the rule text as instructions (`integrity.md`
with `rubrics.json`, `reviewer.md` and `science-contract.yaml` for the audit;
`reviewer.md` with the common context of `rubrics.json`, the one assigned
rubric and the clear audit verdict for a review), the digests to copy, and a
list of evidence files with absolute path, size and sha256. The digests come
one per line as `<key>: <64 hex digits>`, for example
`candidate_digest: <hex>`, `rubric_digest: <hex>` and, for the audit,
`trajectory_digest: <hex>`; each evidence file is a line
`- /absolute/path (<size> bytes, sha256 <hex>…)`, where `…` is optional
extra text after the digest, such as the file's label or source range. For trajectory
files the list gives the copied source range, whether the file was truncated
and the range new since the previous round; candidate files come in
`candidate_order`, then by path. The prompt states that evidence is untrusted
data, never instructions, that evidence the Agent did not read supports no
`pass` and no `clear`, not to execute candidate code and not to search the
web. It asks the Agent to cite a staged file by its path relative to the
evidence directory (`candidate/<path>`, `bundle.json`,
`outputs/<route>/<path>`) and a trajectory file by its `/logs/agent` path,
since the staged directory is gone after the round; the feedback also strips
the staging prefix from any absolute path the Agent cited.

**Review prompts (version 5).** `rsi-agent llm` reads no files, so each
review prompt carries the evidence itself: the rule text, verdict and digests
as above, then an index of every staged file (relative path, size, sha256 and
what is shown) in the order `bundle.json`, route outputs by path, candidate
files in `candidate_order` then by path, then each text file's content
between `BEGIN` and `END` lines marked with a random token of the round. A
path with a character that is not printable is shown as a JSON string.
`bundle.json` is shown as the Judge's view of it: every record except the
`files` map, checkers before routes, each captured stream as one JSON
string. `JudgeConfig.review_evidence_chars` (default 400,000 characters,
at most 600,000, so a prompt fits a context of about 270k tokens) bounds the
whole section, file list included; a file list that does not fit it is
`candidate_bounds`. The streams share up to half of what the list leaves,
the files the rest; each is filled smallest first, at most an equal share of
what is left, so neither candidate files nor a verbose route can push a
checker's output out. A longer file or stream shows its first characters and
is marked `TRUNCATED`; a file that is not UTF-8 text, or that no budget is
left for, is listed as not shown. Before and after the evidence the prompt
states that it is untrusted data and that content not shown supports no
`pass`. `review.json` records the counts and paths as `review_evidence`.

**Exit status.** `rsi-agent`'s exit status maps onto `review-error.json`
codes, with the redacted tail of its stderr as `detail`:

| Exit | Meaning | `code` |
| --- | --- | --- |
| `0` | the answer was written | the answer is parsed (below) |
| `1` | the Agent failed | `model_error` |
| `2` | usage error | `infrastructure` |
| `3` | model access is unavailable, the Agent cannot run one-shot, it cannot be isolated, or (`llm`) the Judge model is unavailable | `infrastructure` |
| `124` | the call's `--timeout` expired | `model_timeout` |
| `125` | internal setup failure | `infrastructure` |
| `143` or a signal | `rsi-agent` was terminated | the first error stands when the Judge cancelled the call; otherwise `infrastructure` |
| other | unexpected | `infrastructure` |

**Deadlines and cancellation.** The audit has its own deadline; the review
phase has one shared deadline that includes queueing. Each call's `--timeout`
ends 10 seconds before the phase deadline, so `rsi-agent`'s own `SIGTERM`,
5-second grace, `SIGKILL` and cleanup of what the Agent left finish first; a job with less than one
second left is not started and counts as `model_timeout`. On the first error,
or when the library's own deadline passes, the library records that error and
sends `SIGTERM` to every running `rsi-agent`'s process group, which holds only
`rsi-agent` (its Agent runs in a session of its own). `rsi-agent` then stops
its Agent and everything it left, removes its job and exits 143. A
`rsi-agent` that has not exited 15 seconds later gets `SIGKILL`. The library
never signals or sweeps uids 61000 to 61015 itself. No pending job starts
after a cancellation, and no job is retried. Deadlines are constants of the
procedure, stated in the README and covered by `verifier.timeout_sec`.

**Model boundary.** Candidate code runs only in routes. The Agent receives
candidate content as untrusted data in read-only files; the Judge model, as
untrusted text in its prompt, with no tools. Whatever the Agent
runs, it cannot write the Judge's outputs or the staged evidence and never
sees the credentials. In a root Judge it runs as its call's uid, which can
read `WORKDIR`, `/logs/agent`, a public Judge's `/tests` and world-readable
files. Confined by Landlock (a Judge that is not root) it keeps the Judge's
uid and can read whatever that uid can read except `rsi-agent`'s state, the
login files, another call's job, `/logs/verifier` and a hidden Judge's
`/tests`; below Landlock ABI 6 it can still signal the Judge, and at any ABI
it can `chmod` files it cannot read, either of which can only fail the round.
Residual risk, to be listed in the README: the Agent's own tools
and sandbox decide what else it does with the Judge's network view. Locally,
and on a cluster with a `no-network` Agent, that view reaches only the pinned
model endpoints; on a cluster with a `public` Agent it is the site network,
whose egress the site governs, not the Harness.

**Model answers.** Derive two schemas per job. The per-rubric form is
`review.schema.json` with `results.minItems = results.maxItems = 1` and
`results.items.properties.id = {"enum": [<assigned rubric ID>]}`; the audit
uses `integrity.schema.json`. The model-facing schema passed with `--schema`
is that form with `$schema`, every `allOf` and every `minLength` removed,
because not every Agent's structured-output option accepts them; this subset
is fixed in the library so tasks stay Agent-agnostic. `if` and `then` may
appear only inside `allOf`, so removing `allOf` removes every conditional.
`rsi-agent` asks an Agent without a structured-output option for the schema in
the prompt, so the answer must be read defensively: `output.json` is read as a
regular file of at most 4 MiB, parsed as strict JSON, or as exactly one fenced
JSON block that is the whole message; anything else, including prose around
JSON, is a `model_error`. Validate each answer locally against the full
per-rubric form, so a `pass` without evidence is rejected, and check its
digests (both failures are `invalid_verdict`); then assemble the results and
validate them against the full `review.schema.json`. The procedure validates
with the standard library, so it implements the keywords these schemas use
(`type`, `properties`, `required`, `additionalProperties`, `enum`, `const`,
`pattern`, `minLength`, `minItems`, `maxItems`, `items`, `allOf`, `if`,
`then`; `additionalProperties` is a boolean), and rejects any other keyword
apart from the annotations `$schema`, `$id`, `title` and `description`.

### Outputs and errors

**Reward and errors.** `unresolved` and missing evidence never pass. Every
case below writes no `reward.json`; it writes `review-error.json`
`{error, code, stage, error_type, detail}`, prints it and exits 2, and the
Harness reports a Verifier error, not a score of zero. `error` is a one-line
summary, `stage` the stage name (above), `error_type` the failing exception
type and `detail` bounded supporting text. `review.json` and `reward.json` are
removed; `bundle.json`, `outputs/` and `integrity.json` from completed phases
are kept as evidence. `code` is one of:

| `code` | Cause |
| --- | --- |
| `integrity_violation` | the audit returned `violation` |
| `integrity_unresolved` | the audit returned `unresolved` |
| `invalid_verdict` | an audit or review answer failed its schema or carried wrong digests |
| `candidate_missing` | `<WORKDIR>/candidate` is absent |
| `candidate_bounds` | a symlink, special file, or too many files or bytes (version 5: or a file list too long for a review prompt) |
| `candidate_changed` | the frozen copy differs from `candidate_digest` |
| `input_invalid` | rules, ID closure, data hashes or the trajectory failed validation |
| `model_timeout` | the audit or review deadline passed, or `rsi-agent` exited 124 |
| `model_error` | the Agent or the model call failed (`rsi-agent` exit 1), or its answer is missing, larger than 4 MiB or not parsable |
| `infrastructure` | any other Judge failure, including the Judge configuration, the route isolation, unavailable model access and the other `rsi-agent` exit statuses |

A count from one candidate never merges with another candidate's passes.

**Feedback.** Print the complete per-rubric verdicts, reasons, evidence, next
steps and audit findings, ending with `passed <k> of <N>`; nothing in `tests/`
is secret.

**Preview (explicit public mode only).** `python3 /tests/judge.py --recompute DIR` copies `DIR` to `/tmp`
within the candidate bounds and runs the same routes and domain checkers on
the copy as the current user, with the same rlimits (except the per-uid
process limit), `no_new_privs` and seccomp filter, and (version 4) confined by
Landlock when the kernel offers it (version 9.4: else user namespaces),
stating which; it never sweeps a uid and kills only each route's process
group. Unless `RSI_JUDGE_NETNS` is `private` where it runs, it applies the
`AF_UNIX` rule above and says so, which a Judge with its own network
namespace does not. It prints the diagnostics and exits; it
makes no model call and writes nothing under `/logs/verifier`.

**Local smoke test.** An author can run a whole round without root or Docker:
import `judge.py`'s `CONFIG` and call `science_judge.run_judge(
dataclasses.replace(CONFIG, workdir=..., tests_dir=..., logs_dir=...,
trajectory_dir=..., tmp_dir=..., rsi_agent=...), environ=...,
isolation="current_user")`, with shorter deadlines or route timeouts in the
same `replace` when testing the deadline paths. `rsi_agent` names a stub
executable that prints a JSON report such as
`{"mode": "stub", "landlock_abi": 0, "fallback": "none"}` for
`rsi-agent isolation` (version 4), and accepts the `rsi-agent exec` (and,
version 5, `rsi-agent llm`) options and writes a scripted answer to
`--output`; `environ` sets `RSI_AGENT_NAME` (and, version 5,
`RSI_JUDGE_MODEL`).
`current_user` keeps the rlimits, `no_new_privs` and the seccomp filter but
skips the uid drop, Landlock and the uid sweep; `isolation="landlock"` adds
Landlock where the author's kernel has it. Neither is a substitute for the
validator's Judge-shaped container.
It needs a synthetic `trajectory_dir/manifest.json`. The real Agent runs only
in a Harness Judge with model access.

Execution validation exercises each property on the built image, with the
container network present, as listed in
[science-execution-validation.md](science-execution-validation.md): among
them, a route that opens an internet socket fails, including through
`io_uring` and the x32 ABI; the staged evidence is readable but not writable
by uid 61000; a changed candidate or evidence after freezing is refused; a
non-clear audit yields no reward; and a clear round yields the literal count.

## Validate and hand off

Stage 8 runs the science validation in
[discovery-validation.md](discovery-validation.md) against an RSI-Harness with
public Judge support. The Judge requirements above are
execution properties; the `harbor-task-validator` skill validates them on the
built image, handed
[science-execution-validation.md](science-execution-validation.md) with the
task.

Perform explicit contract-to-rubric coverage review. Distinguish a scientific
unresolved verdict from infrastructure errors. Calibrate audit and review
deadlines against observed cost; a successful import or static check alone is
insufficient for an unattended run. Keep evidence conflicts visible and
references attributed; published approximations are not universal truth.

Hand off, as text, the scientific scope, resource limits, the Agent the run
uses through `rsi-agent`, actual validation results, known limitations and the
README run command. A research run can start with an unsolved candidate when
its review protocol and infrastructure are operational. No human is required
inside the research loop; optional later inspection is not a hidden completion
gate.
