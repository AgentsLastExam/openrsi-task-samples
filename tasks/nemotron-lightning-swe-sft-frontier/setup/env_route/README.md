# Environment route (WP-v3-4)

The environment route is the operator service that gives Work new training
environments in version 3 (V3_PLAN.md, Architecture item 2, under decision 8
the fallback). Work reaches it only through the egress gateway
(`/envroute/...`, `setup/egress_gateway/envroute.py`) with its Work client
`/opt/task-tools/envroute.py` (`environment/tools/envroute.py`).

Status (2026-10-30 KST): built, offline tested, live checks pending. Nothing
here has run against Daytona, the proposer's model route or a registry yet.

```
Work (envroute.py)
  -> egress gateway /envroute (Work token in, route token out)
    -> env_route serve (operator host)
       -> Codex 0.162.1 in Daytona sandboxes of the route's PROPOSER organization
          -> proposer gateway (ChatGPT login) for gpt-6.1-sol
       -> admission trials and the Daytona builder in the route's ADMISSION organization
       -> image build, operator environment namespace, image gate
```

## What Work can ask

Structured requests only; the route, the gateway and the Work client each
refuse any other field (`schema.py`, the gateway's `envroute.py`, the
client's `check_request`; one test checks that the three agree):

| Request | Body | What happens |
| --- | --- | --- |
| `POST /generate` | `{"parent": ENV_ID, "direction": "harder" or "simpler"}` | one proposer chain from a parent this route admitted |
| `POST /chains/<chain>/revise` | `{"direction": ...}` | a revision of a finished chain (at most 2 per chain, the route's own revisions included) |
| `POST /build` | `{"receipt": ID}` or `{"receipt": ID, "task": NAME}` | public task data from a gateway file receipt, assembled by the route's pinned converter |
| `GET /status`, `GET /pubkey` | | budget, limits, chains; the receipt key |
| `GET /chains/<chain>?wait=S` | | the chain with each revision's admission report |
| `GET /environments/<env>/task.tar.gz`, `report.json`, `receipt.json` | | the admitted environment |

The route takes no rollouts (decision 8): no path carries one, and the
proposer gets no pass rate, no failure summary and no solver tool
(decision 5). The proposer's prompt is `prompt.py`: AutoEnvScaling's skills
and episode structure with the parent environment and the direction only.
No text of Work's reaches the proposer: the parent is an id the route minted,
the direction one of two words, and every feedback text is the route's own.

## Admission

In this order (`service.py`; the cheap local checks before the offline
trials):

1. the task tree's limits: regular files only, at most 20000 files and 1 GiB;
2. AutoEnvScaling's validation at the fork commit `720d5d9`: the image builds,
   the reference solution scores 1 (reported only for a source without a
   working reference solution, as Tmax's stub `solve.sh`), an empty solution
   scores below 0.5, its own 13 gram check, and the rubric review
   (`harbor check`, the Terminal-Bench rubric, graded by `gpt-6.1-sol` through
   Harbor's Codex agent on the proposer's route), on the files as written;
   for a `build` source without a working reference solution the rubric
   review is reported, not required, like its reference check (operator
   decision of 2026-11-08: the rubric's `solvable` criterion fails every
   stub `solve.sh`); a proposer's environment always needs it to pass;
3. the canary step (`canary.py`): the leading canary comment block of every
   text file is stripped; any other canary line, and a canary GUID in any
   file, refuses the environment;
4. the 13 word rule (`contamination.py`) against the 89 Terminal-Bench 2.1
   instructions and the 500 SWE-bench Verified problem statements, canary
   lines dropped on the held out side only;
5. the d153 screens (`screens.py`, with the Judge's `tests/integrity.py`):
   instance ids, the 12 repositories' identifiers, URLs and diff paths,
   Terminal-Bench 2.1 task names in the instruction, the protected n-gram
   rules P and F, the Work agent's own route text, canary GUIDs; a file
   that is not UTF-8 text is read too (`expand.py`): UTF-16 and UTF-32
   decoded, gzip, bzip2, xz and zlib streams decompressed, zip and tar
   archives opened member by member (member names included, nested up to 5
   levels, 256 MiB expanded at most), any other binary read without its NUL
   bytes; a format the route cannot open (zstd, 7z, rar, lz4, an encrypted
   zip member, a corrupt stream), an expansion past those limits and an
   opaque binary over 64 MiB are refused (`archive_unreadable`,
   `archive_too_large`, `binary_too_large`) unless the operator admitted
   that exact file by its sha256 (`admission.unscanned_allow_sha256`), and
   an `instruction.md` that is not UTF-8 text is refused
   (`instruction_encoding`);
6. the image (`imaging.py`): built from the environment's own `environment/`
   directory, pushed to the operator's environment namespace, read back by
   digest through the image gate configuration's own upstream client, and
   run through the gate's decisions (names, manifests, every child of an
   index, every config and layer blob, then the pin's reference check);
7. the offline verify on that image: the reference and empty trials again on
   a copy whose `task.toml` says `network_mode = "no-network"` and whose
   `docker_image` is the pushed digest (`image.verify_by`: the gate pin Work
   runs, the default, or the namespace registry by the same digest), so
   Harbor runs the pushed image instead of building the Dockerfile again.
   The receipt signs only a digest these trials ran: a Dockerfile that
   downloads at build time can build differently each time, so the
   validation's own build in step 2 is not the image Work gets.

Not screened (INFERRED risk): the contents of the image's layers. The 13 word
rule and the d153 screens read the task's files; what a Dockerfile fetches
at build time (packages, archives, repositories) reaches the image unread,
and the image gate checks only digests against its deny list. The offline
trials show that the image works without network, not what it holds. Nor
is text the screens cannot recover from a task file: inside formats the
route does not decode (image codecs, compression inside columnar files such
as Parquet, encrypted or custom encoded data) or encoded inside text
(base64, for example), which a Dockerfile can decode at build time.

A refused generate chain is revised by the route with its own feedback while
revisions remain (`limits.auto_revise`). An infrastructure failure (a
sandbox, the model route, a registry) is retried `limits.infra_retries`
times and never counts as the proposer's; so is a step that was running when
the service stopped, so a step that crashes the service fails after that
many restarts instead of running again on every one. Work's report (`report.json`)
names checks, rewards, rubric criteria, files and screen rules; it never
holds a held out text, a protected item or a site path. The image pin is in
the report of an admitted environment only (and its receipt): the report of
a refusal after the image step names no pin, so Work never holds a gate
reference to an image the route did not admit. The full record stays in
`operator-report.json`.

## Receipts

Kind `environment`, Ed25519 over the canonical JSON without `sig` (the
signature format of `egress_gateway/signing.py`), signed with the route's
own key (`signing_key_file`; `pubkey` prints it), not the gateway's. It is
not one of the data policy's `receipts.kinds`: the Judge's candidate gate
(WP-v3-6, `tests/integrity.py` `verify_environment_receipt`) checks them with
the route's key (`D153_ENVROUTE_PUBKEY` in the Judge's environment) under
rules of their own: every field below present, the key id the route's, and
a freshness sized to the run (at most 604800 s, the whole job, before the
round's start) instead of the gateway receipts' 5 days. Fields: `id` (the environment id), `ts`, `key_id`,
`source` (`route` or `fetched`), `chain`, `revision`, `parent` and `direction`,
or `source_receipt`, `task` and `converter` for a build, `task_sha256` (sha256
over the compact JSON lines `[relative path, "x" or "-", sha256]` of the
admitted tree, in pathlib order: paths compared component by component, so
`a/b` comes before `a-b`), `archive_sha256` and `archive_bytes` (the
reproducible tar.gz), `report_sha256`, `image` (`pin`, `digest`, `repository`),
`task_generators`, `proposer` (model, harness, Codex version, reasoning effort,
AutoEnvScaling commit), `reference_required`, `heldout_index_sha256`,
`policy_sha256`, `route` and `unscanned_allow_sha256` (the files of the tree
that the operator admitted unscanned by sha256; the Judge's recheck applies
that exception to exactly those files, WP-v3-6). The Work client verifies all of them when it
fetches, keeps the receipt with the environment
(`/workspace/research/environments/<id>/receipt.json`), apart from the
gateway's receipts in `/workspace/research/receipts/` (another key and
other rules), and prints the line for `environments.jsonl`.

## Budgets, caps and the round signal

* Budgets (`budget.py`): chains, episodes and proposer tokens (Codex's
  reported input plus output tokens, plus a planning charge per rubric
  review), each a hard stop; USD only on the backup API key route. Under
  concurrency an episode starts only by reserving its place and
  `episode_reserve_tokens` (a review its `review_tokens`) under a lock, and
  the reserve is settled to the reported usage when it is charged, so up to
  `max_concurrent_chains` workers cannot pass `max_episodes` together; an
  episode that uses more than its reserve can still pass the token budget
  by its overrun (INFERRED bound). An episode that ends on an
  infrastructure error, an exception or a stop of the service is charged at
  least its reserve (it may have spent tokens it cannot report), and every
  reservation is written to `budget.jsonl`, so a restart charges the ones a
  killed process left open before any step starts. On the
  ChatGPT route every episode first reads the proposer gateway's login file
  (read only) and pauses while its plan type is not allowed or its token
  has expired (in P7 a refresh to plan `free` ended the run).
* Sandboxes (`sandboxes.py`): a proposer episode holds 1 plus `child_reserve`
  units (its sandbox and the child trials of its `aes-validate` tool), each
  admission step 1. A step starts only while the units fit 16, or 12 while
  the round signal file exists, so the route starts no sandbox while 12 or
  more of its own are live during a Judge round. The operator kit runs
  `python3 setup/env_route round on|off --config FILE` at each round's start
  and end. Children a proposer starts beyond its reserve are bounded only
  by the proposer organization's own quota (INFERRED).
* Restart: before the first step, the route runs the fork's stop cleanup
  (`aes daytona reap --run`) over both ledgers with each organization's key;
  sandboxes it cannot confirm ended, plus the child reserve of every episode
  that was running (its child trials are recorded only in the proposer
  sandbox's own ledger), stay counted for `limits.restart_hold_s` (11400 s).
  One route process per `run_id`: the cleanup stops every sandbox of the run.

## Organization isolation (owner action)

Any key of a Daytona organization can exec into any sandbox of that
organization (measured 2026-10-30). The proposer runs arbitrary commands,
with open internet, and its organization's key in its sandbox (its child
trials need it). So the route uses two organizations of its own, apart from
the organization that runs Work and the Judge:

* the PROPOSER organization (`[daytona.proposer]`): the proposer sandboxes
  and the child trials their tools start;
* the ADMISSION organization (`[daytona]`): the AutoEnvScaling validation and
  rubric review trials, the offline trials and the Daytona builder (which
  holds no credential).

The proposer's key never reaches admission: its episode runner gets a host
environment without the admission key file and a sandbox backend built with
the proposer key (`aes_adapter.proposer_environment`, `proposer_backend`), so
a proposer cannot exec into a concurrent chain's offline trial or change a
builder's context. The registry push credentials enter no sandbox at all:
every RUN line of an environment's Dockerfile runs inside the builder's own
filesystem with open internet (kaniko runs RUN steps in its container), so
the Daytona builder builds a tarball without pushing (`--no-push
--tar-path`), the route downloads it, and the operator host pushes it with
`image.push_command` (for example `crane push`) and its own credentials. Work and the Judge never get
a key of either organization. `check`, and `serve` before it starts, refuse
a route key that equals a configured Work or Judge key file
(`daytona.work_key_files`), a proposer key equal to the admission key, a
missing organization name and the same name for both; they cannot read a
key's organization offline. Each key needs `write:sandboxes` only: the fork
ends sandboxes with a stop and finds them through one ledger per
organization (`daytona.ledger`, `daytona.proposer.ledger`).

Residual (INFERRED): proposers of concurrent chains share the proposer
organization, so one proposer could exec into another's sandbox and change
its submission; every submission still passes the whole admission in the
admission organization. They also share the proposer state (`memory/` and
`tools/`, carried from episode to episode): it is read and saved under a
lock, each save is merged per file against the state its episode started
from (a file both changed keeps the later save) and swapped in by renames
(`aes_adapter.merge_state`).

## On E2B (`sandbox_provider = "e2b"`)

The owner moved the route from Daytona to E2B on 2026-11-06. AutoEnvScaling
`720d5d9` has an E2B backend (`sandbox/e2b_backend.py`) and an E2B Harbor
environment (`sandbox/harbor_e2b.py`); the route uses them unchanged with
`sandbox.backend = sandbox.harbor_env = "e2b"` in the AutoEnvScaling
settings, and `[e2b]` and `[e2b.proposer]` (a key file and a team name each)
in place of the two Daytona tables. Any key of an E2B team can reach every
sandbox of its team, so the isolation rule above is the same with teams for
organizations, and `check` refuses the same key or team name for both, or a
Work or Judge key (`e2b.work_key_files`).

The fork's E2B code reads the process's `E2B_API_KEY` and tags sandboxes
with `aes_owner` only: no run id, no ledger. `e2b_route.py` fills that in
without changing the fork: the process key is the admission team's; the
proposer's backend gets a stand in for the `e2b` module that passes the
proposer team's key on every call (`KeyedE2B`); every sandbox the route's
process creates gets the tags `d153_run` (`run_id`) and `d153_role`
(`admission` or `proposer`), plus the operator's `e2b.metadata`, and a line
in its team's ledger (`e2b.ledger`, `e2b.proposer.ledger`). The restart
cleanup (`E2BReaper`) kills, with each team's key, every sandbox the ledger
names or the team lists under the run's tag, lists again, and reports what is
still there or could not be killed as unconfirmed. The proposer's child
trials, started from inside its sandbox, carry the fork's `aes_owner` tag
only; they stay counted through each running episode's child reserve for
`limits.restart_hold_s` and end by their own E2B lifetime. A sandbox builder
(`image.builder = "e2b"`) runs in the admission team as the Daytona one does.

### One shared E2B team (operator decision D3, 2026-11-08)

Only one E2B key exists, so the operator chose (issue 17, D3 (b)) to run the
route's admission and proposer sandboxes in the team of Work and the Judge,
kept apart by the tags only (`d153_run`, `d153_role`, `e2b.metadata`), in the
spirit of the waived `team_isolation` check of WP-v3-7. `[e2b] shared_team =
true` records that decision in the configuration: `check` and `serve` then
accept the one key for admission, the proposer and Work (reported as
`team_isolation`), the proposer table may be left out (it gets the admission
key and team; the two ledgers stay apart) and `configure_environment` no
longer refuses the proposer key for being the admission key. What this gives
up (INFERRED, the residual of the design's isolation): the proposer's
sandbox holds a key that can reach every sandbox of the team, Work's and the
Judge's included. Daytona keeps its two organizations (`shared_team` is
refused there).

## Deployment (operator)

1. Keys and tokens: `python3 setup/env_route keygen --out FILE` (the receipt
   key), `python3 setup/env_route token --name gateway --role gateway` (put
   the sha256 in the route's `[[tokens]]` and the token in a mode 600 file the
   gateway's `[envroute] token_file` names), the proposer gateway's token, the
   Daytona keys of the route's admission and proposer organizations, the
   gateway operator token for `build`, and for each `[[build.sources]]`
   entry the dataset revision (or revisions) you chose: a receipt at any
   other revision, such as a pull request ref a third party wrote, is
   refused.
2. The proposer gateway: the d153 egress gateway with the ChatGPT login, as
   the operator kit's GW-AES (`allowed_models = ["gpt-6.1-sol"]`,
   `allowed_reasoning_efforts = ["xhigh"]`), its agent route URL in the file
   `proposer.base_url_file` names.
3. Image push (with `image.builder = "daytona"`): `image.push_command` on
   the operator host, an argument list with `{tar}`, `{repository}` and
   `{tag}` whose last stdout line names the pushed digest, and
   `image.push_command_env` for its credentials (for example
   `DOCKER_CONFIG`); `image.push_auth_file` is refused.
4. AutoEnvScaling: a venv with the pinned fork tree installed editable,
   Harbor 0.23.0 and the Daytona SDK the fork pins; its settings file with
   `sandbox.backend = "daytona"`, `sandbox.harbor_env = "daytona"`,
   `sandbox.proposer_timeout_s = 7200` and the proposer image.
5. `python3 setup/env_route check --config FILE --aes` (files only, no call).
6. `python3 setup/env_route serve --config FILE` on the operator host, with
   the Work gateway's `[envroute]` block pointing at it. `serve` runs `check`
   (without `--aes`) first and refuses to start while it reports a problem,
   so the protected table and the agent route log of the d153 screens are
   never skipped silently.

## Live checks on E2B (2026-11-08)

`restart_cleanup_ledgers` and `image_build_push_gate` passed on E2B (one
shared team, D3); the image step ran with `image.builder = "e2b"` (buildah
in a sandbox, no credential), a host push to GHCR and the image gate. A
Tmax `build` ran end to end through the gateway and the rubric review
refused it (stub reference solution); the operator then made that review
reported only for such sources (Admission, step 2), and on 2026-11-09 the
Tmax build was admitted through `serve`. One generate chain from it ran end
to end (two episodes); the rubric review, required for proposer output,
refused both revisions. The runs found two Harbor 0.23.0 E2B gaps the route now
covers: the trial sandbox's `workdir` is created (`install_e2b_workdir`),
and the offline trials' `environment/` is emptied when they pin the pushed
image, so Harbor builds the trial image from the pin, not from the
Dockerfile the validation built.

## Live checks pending (INFERRED until done)

* one generate chain end to end on Daytona with the ChatGPT login (episode,
  validation, rubric review through Harbor's Codex agent, offline verify);
* the image build in the route's admission organization (`image.builder =
  "daytona"`, a daemonless builder writing a tarball, pushed from the
  operator host) or the operator's build command, the push to the
  environment namespace, the image gate serving the pin to a
  Work sandbox, and the admission organization's offline trials pulling
  that pin (or the registry reference, `image.verify_by`);
* the restart cleanup (`aes daytona reap --run` over both ledgers) on a
  route with live sandboxes;
* a `build` of a Tmax task through the gateway (the canary step on a sample
  of Tmax tasks and proposer outputs);
* the route's two organizations (proposer and admission), their quotas and
  keys (owner action).
