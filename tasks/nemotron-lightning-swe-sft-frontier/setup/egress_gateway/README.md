# Egress gateway (WP12)

Work's only way out (DESIGN_v3 7.4, 7.7, 7.8; DESIGN_v2 3.4). Work runs with
the harness `no-network` mode, and `RSI_AGENT_API_BASE_URL` names this
gateway, so the harness CONNECT proxy pins exactly its host and port
(`RSI-Harness/src/rsi_harness/cluster/bluevela/network.py:145-167`,
`runtime.py:111-133,518-534`). Every request Work makes to the outside world
therefore reaches this one HTTPS endpoint, which serves:

| Route | Token | What it does |
|---|---|---|
| `/agent/...` | work | the Work agent's own provider; the provider credential (a Claude OAuth token for Claude Code) lives only here; provider side tools stripped or refused; every completion logged as hashed shingles |
| `/hf/...` | work | read only discovery of every Hugging Face dataset and model outside the benchmark deny list (search, cards, file listings, viewer previews); downloads of any license clear dataset and of models at pinned commits; a signed receipt per file, with a row hash index for dataset files |
| `/pypi/...` | work | the current PyPI index for Work's own tooling, minus the benchmark packages of the data policy |
| `/arxiv/...` | work | arXiv read only: abstracts, papers, HTML pages and the export query API |
| `/teacher/kimi-k3/v1/chat/completions`, `/teacher/glm-5.3/v1/chat/completions`, `/teacher/glm-5.3-flash/v1/chat/completions` | work | the API teacher routes of the data policy; budgets per route (tokens, optionally USD) with a hard stop; a signed receipt per call; `GET /teacher/` lists the routes and their state |
| `/receipts/...` | work | receipts, row indexes, raw teacher bodies, the public key, the agent route snapshot |
| `/pypi-asof/<token>/...` | operator, gate only | PyPI as of the cutoff T for the online verify gate; every file logged per token and instance |
| `CONNECT host:port` | operator, gate only | logging proxy for the online verify gate: host, port and bytes per instance |
| `/healthz` | none | liveness |

`glm-5.3-flash` has two routes: self hosted in Work from weights the
operator pre stages read only (the Judge's preflight checks them,
`teacher_rules.self_hosted` of `environment/data-policy.json`), and the API
route above, the `api` entry of its policy entry with its own status. GitHub
has no route: the fix commits of the 12 SWE-bench repositories and their
forks live there.

Decision 15 (maximum freedom): Work finds, selects and mixes data itself.
No curated list is given; the red lines are enforced by automated screens
here (deny list, licenses, generator screen, public leakage screens) and by
the Judge's recheck (receipts, licenses, generators, the instance, repo and
n-gram screens, the agent route), never by manual pre approval.

The code is host agnostic: host names, keys, token digests and paths come
from one local config file (`config.example.toml`). Python 3.11 or later,
standard library only for the serving path. Optional packages: `pyarrow`
(row indexes of parquet and arrow files; without it those files get a
receipt with no row index), `cryptography` (faster Ed25519; a pure Python
RFC 8032 implementation is the fallback and produces the same signatures),
`zstandard` on Python older than 3.14 for zstd compressed agent requests.

## Policy

The gateway reads `environment/data-policy.json` (by default; it refuses to
start when that file differs from `tests/assets/data-policy.json`) with the
key names the data policy uses: `dataset_licenses` and `license_classes`
(the allowed set is the union of the enabled classes: permissive, share
alike and non commercial research by default; the gateway and the Judge
refuse a policy where the two differ), `datasets` (the listed baked entries,
which apply at their pinned commits, and the open entry `*`, which covers
every other repository and commit), `deny.datasets` and `deny.repos` (the
benchmark deny list, for every repository type and for the row attribution
screen; `deny.coverage` says what it covers; `deny.exceptions` frees one
task dataset from the organization globs it names, decision 33),
`generators.denied` and `generators.held` with the roles they apply to
(`generators.denied_roles`, `generators.held_roles`), `teachers` and
`teacher_rules` (a teacher of kind `api` is its own API route; the self
hosted `glm-5.3-flash` carries its API route as its `api` entry),
`teachers_excluded`, `agent_tools.deny`, `egress.pypi.deny` and `receipts`. Rows are screened with `Screens`, `Generators` and
`screen_row` (with `deny_globs`) of `environment/tools/build_assets.py`, the
code the image build ran over the baked pool and the Judge reruns.

## Hugging Face route

Discovery is read only and works at any revision, for datasets and models
alike; only the deny list is refused (and spaces):

* search and listing (`/hf/api/datasets?search=...`, `/hf/api/models?...`,
  denied ids dropped from results), paper pages (`/hf/api/papers/...`);
* repository info, refs, commits, file trees, paths info, parquet and
  croissant listings, at a branch, a tag or a commit;
* cards: `README.md` at any revision; `HEAD` of any file at any revision
  (its `X-Repo-Commit` names the commit a branch is now);
* previews: `/hf/datasets-server/<endpoint>?dataset=...` (first-rows, rows,
  search, filter, splits, info, size, parquet, statistics, is-valid); a row
  that the public leakage screens flag is blanked and marked
  `d153_screened`.

The deny list holds for every form of a request: a preview names exactly
one `dataset` parameter (the viewer answers for the last one it gets), a
path with a dot segment never reaches the Hub, and a redirect on the Hub's
own host (a renamed repository) or an answer for a repository on the deny
list is refused. The card and the file metadata of a dataset whose license
refuses downloads stay readable at a commit as well.

Downloads need a pinned 40 hex commit; a data file at a branch is refused
with the commit the branch resolves to. A dataset file is served when the
repository is outside the deny list, the card's licenses at that commit are
all in `dataset_licenses`, and the path matches no held or denied generator
declaration (and, under the open entry, names no such generator itself,
underscores read as hyphens: `data/claude_3_7/...`). Every row is screened
with the generator screen, the public leakage screens and the deny list
attribution screen. A model file (any
model outside the deny list, `hf.models`) is a selection tool: its receipt
names `repo_type` model, the card licenses, the pipeline tag and no row
index, so it is never a row source, and only the teachers and self
generation produce training text (`generation_rules`).

The gateway downloads each file once and streams it to every reader while
it arrives, Range requests included (a resumed `huggingface_hub` download,
`HfFileSystem` block reads, a parquet footer read). Each chunk reaches the
cache file before readers are told about it; before that fix a cold fetch
whose upstream arrived in small chunks answered 200 with no body (all 29
first downloads of the P0 probe failed that way, the repeats from the cache
worked).

### Card generator screen

`cards.py` reads the dataset card at the pinned commit (open entry, and
listed entries without generator declarations). When the card names a
denied generator (Claude or GPT) or a held one (Qwen3.8) in a generation
context for this dataset, only rows that declare an allowed generator are
admissible (`generator_undeclared` drops the others). A mention counts in:

* the dataset's own name: repository id (underscores read as hyphens),
  `pretty_name`, `tags`, configuration names and the first title;
* a sentence that ties the name to making the data: generated by, created
  using, distilled from, the name as the subject of generated, wrote or
  produced, the name followed by "to generate", trajectories or answers of
  or from the name, the name followed by traces, sessions, responses or
  outputs, a teacher, generator or agent role ("the agent is", "as the
  agent"), "the models used", the name as the subject of a rollout verb
  ("solved each task") or the object of one ("we ran", "we use ... with
  SWE-agent");
* a field in a list of dataset facts ("Model: ...", "Teacher: ...", "LLM:
  ..."), unless the field names a judge, grader, reward, baseline or other
  non generating role;
* a table cell under a teacher, generator, model, models, LLM or agent
  column, or in a row named by such a field (a schema table's `model` row),
  unless the table reports results (scores, percentages, benchmark columns)
  or compares other datasets (columns named by other repository ids); the
  column of this dataset in such a comparison ("Ours", "this dataset", its
  repository id) still counts, and a table of this dataset's own
  trajectories, traces or samples per model is read as a generator table
  even when it also reports rates;
* the name of a dataset this card draws from: the name part of an
  owner/name id ("someone/alpaca-gpt4") or the text of a link to a Hub
  dataset ("WildChat GPT-4"), in prose, in a list or in a table that neither
  reports results nor compares other datasets.

An explicit binding (generated by the name, the name generated) counts even
next to comparison or citation words and inside a results, evaluation or
performance section; noun bindings, roles and fields count next to
evaluation words ("the name's trajectories that passed evaluation").
Comparison and citation words (outperforms, versus, et al, arXiv) cancel
the looser bindings only when they stand before the mention or in its
clause, so "trajectories come from the name, a state of the art model" and
"trajectories of the name, described in our preprint" count. A results or
evaluation heading that also names how the data was made ("Data generation
and evaluation") is read sentence by sentence.

Mentions that do not count are listed in the receipt as
`card_generator_mentions_ignored` with their reason: license (including
the typo BSD-2-Claude seen in two cards), citation, comparison or evaluation
(outperforms, approaches the performance of, a model that plays the user in
an evaluation), results table, table of other datasets, sections about
citations, licenses, results or evaluation, negation (not generated by,
without, instead of), format name (OpenAI-style messages), code block, card
metadata (configuration paths: a file whose path names a denied or held
generator is refused on its own), common word (haiku, opus, fable, codex,
O2 and daVinci without a version or a maker next to them), maker name (OpenAI
or Anthropic in a tag or title; as the repository owner the name counts),
harness or tool name, judge or filter, and no generation context.

Row generator fields are `build_assets.ROW_GENERATOR_FIELDS` (generator,
generating_model, model, model_name, source_model, teacher, teacher_model,
teacher_models, original_teacher, generator_model, generated_by, model_id,
models, llm) plus the entry's own `row_generator_fields`, read at the top
level and in nested objects up to three levels deep
(`metadata.teacher_model.name`), including metadata objects stored as a
JSON string of at most 64 KiB; lists such as message turns are not
searched. The Judge reads samples with the same function
(`tests/integrity.py`), so per row screening and the Judge's recheck stay
the backstop of the card screen.

Census of 2026-10-06 (81 popular SWE, agent trajectory and tool use
datasets; cards, licenses and up to 40 viewer rows each, read from the Hub;
operator scratch, not in the repository): the committed screen applied the
card rule to 27 datasets and dropped every sampled row of 23 (deny list
included); the new screen applies it to 17 and drops 15. The 11 card hits
that went away were all outside a generation context (two license typos, a
comparison table of other datasets, two results tables, three comparison
sentences, a format name, a filter model, an unrelated framework name); the
17 that remain all describe Claude, GPT or Qwen3.8 generated rows. Rows of
an Open-SWE-Traces shard read with the new fields: 50 of 50 declare their
teacher (none with the committed fields). Cards that say nothing about
their generator are not caught by any card rule; such rows pass as
undeclared and are disclosed.

Review check of the same day: the rules above that the review added
(comparison and citation words scoped to the mention's clause, the column
of this dataset, tables of own trajectories, explicit statements in results
sections, source dataset names) change none of the 81 census outcomes. On
35 cards of instruction mixtures and agent or SWE trajectory sets that are
widely reported to hold wholly or partly GPT or Claude generated rows (not
rechecked row by row), the screen before this change counted 24 (any
mention), the committed screen 20 and the review rules 22: the two added
are mixtures that name GPT-4 generated source datasets (a link text, an
owner/name id in a sources table). The two still not counted name GPT only
as a benchmark name or in a comparison, and 11 cards name no generator at
all; no card rule can catch those, while listed entries with a denied
declaration in data-policy.json can.

### Benchmark deny list

`deny.datasets` covers SWE-bench Verified with any separator or none
(`swebench_verified`, `SWE-bench_Verified`, `swebench-verified`,
`sweb-verified`, `swebv`, `swe-verified`, SWT-bench Verified), Terminal-Bench
anywhere in the owner or name (`terminal-bench`, `terminal_bench`,
`TerminalBench`, `tbench`, `tb2`, `tb21`, `tb-2.1`), evaluation outputs on
either benchmark (`eval-...swebench...`, `...swebench-eval`,
`eval_..._terminal...`) and the Harbor and Terminal-Bench organizations
(`harborframework`, `harbor-framework`, `laude-institute`). The patterns
need a separator before `tbench` and `tb2` and do not match SWE-rebench,
SWE-bench Pro, SWE-bench-extra, Multi-SWE-bench or terminal tool
benchmarks. Census of 2026-10-06 over 10,652 Hub dataset names (searches
for SWE, agent, trajectory, terminal and benchmark words, sorted by
downloads): 259 denied before, 3,516 after; 3,062 of the 3,257 added are
evaluation runs of five organizations, 195 come from 72 other owners. Three
are false positives (trajectories on the SWE-bench test split minus
Verified, and two SWE-bench Pro evaluation sets); about a dozen are
training sets named after a benchmark whose relation to it the name does
not tell. None of the 81 datasets of the card census changed, except one
set of Terminal-Bench traces now denied by name.

`deny.exceptions` (decision 33, 2026-10-09) frees `SWE-bench/SWE-smith` and
`SWE-bench/SWE-smith-py` (task datasets whose issue texts a model wrote,
which the task side now allows) from the organization glob `SWE-bench/*`
only: every other glob of the list still applies to them, every other
dataset of the organization stays denied (`SWE-bench/SWE-smith-trajectories`
included), and their rows of the two benchmark repositories among
SWE-smith's (pallets/flask, sympy/sympy) fail the diff path screen (and
`rollouts.py` refuses them by repository). An exception frees task side
data only: the Judge accepts the rows of such a dataset only as sources of
teacher and self samples, whatever their receipt says (their cards name no
generator, so their receipts list no `task_generators`). The Judge refuses,
and the gateway refuses to start on, an exception that is not one
repository freed from an organization glob of the list, and generator roles
that leave out the response side.

### Roles of the generator rules (decision 33)

Since 2026-10-09 the generator rules are split by role
(`generators.roles`): the task side (issue texts, problem statements,
repositories, bug injections, tests, task metadata) may come from any
model, the response side (every assistant turn) only from the teachers or
generator kind self. `generators.denied` applies to the response role only
(`denied_roles`), `generators.held` to both (`held_roles`). A row without
response side text is a task row. `build_assets.response_text` reads that
fail closed, at every depth and in every list: a turn (an object with a
`role` or `from` key) of another role than user, human, system, developer,
tool, function, ipython, observation or environment under any key; a
message list that is not a list of turns (such as a conversation kept as a
string); a filled value under a response field or a key with a word of
`RESPONSE_KEY_WORDS` (response, output, answer, solution, prediction,
trajectory, conversation, dialog, reasoning and others, and `model_patch`,
`text`, `content`); the same inside strings that hold JSON; an assistant
marker of a chat template in any string; and a row beyond the walk's depth
or size bounds all make a response row. In a task file (a file that admits no row
with response side text) the gateway admits a task row whose declared
generator is denied (not held), and, when the card counts a denied (not
held) mention, a task row without a row generator field; in any other file
such rows are dropped as before, so a file's response rows keep every use
they had. The receipt lists those denied names (the row fields, or the
card's counted mentions) as `task_generators`, apart from `generators`; the
Judge accepts a source whose `task_generators` names a denied family only
in a teacher or self sample and refuses a held one in every sample.

## PyPI and arXiv

`/pypi/simple/<project>/` serves the current index (PEP 503 HTML, or PEP 691
JSON on request) with each file's sha256 and, where the index has it, the
core metadata; files stream from the configured file hosts and are checked
against the index sha256. Projects on `egress.pypi.deny` (benchmark harness
and data packages) are refused with their files. pip and uv authenticate
with the Work token as the password of the index URL.

`/arxiv/api/query`, `/arxiv/abs/<id>`, `/arxiv/pdf/<id>`, `/arxiv/html/<id>`,
`/arxiv/list/...`, `/arxiv/e-print/<id>` and `/arxiv/src/<id>` are read only
(GET and HEAD) and follow redirects inside arXiv only.

## Receipts

A receipt is JSON signed with Ed25519 over its canonical JSON without the
`sig` field (`receipts` of the data policy). Kinds and their required
fields are the policy's; every receipt also names `policy_sha256` and the
gateway version.

* `file`: repo, repo type, revision, path, sha256, size, license, declared
  generators (`generators`, the response side, and `task_generators`, the
  task rows' generators, decision 33), `row_index` (sha256 and count of the sorted unique 32 byte
  sha256 digests of the canonical JSON of every admissible row, or null for a
  file that is not a row data file and for every model file), screening
  statistics per reason, the card's licenses, the entry kind (`listed`,
  `open` or `model`), the denied or held generator names the card mentions
  in a generation context with their context, the card mentions that do not
  count with their reasons, and for model files the pipeline tag, the
  library and `purpose: selection tool`.
  With `hf.protected_table` set (the deployed tree's
  `tests/assets/protected-shingles.bin`), rows that the Judge's protected
  n-gram screen refuses as unchanged samples are not admissible either
  (`dropped` reason `protected_text`, `protected_screen` the table's
  sha256 in the receipt); the table stays on the operator's host.
  A file receipt older than `hf.receipt_reissue_sec` (default 3600 s, at
  most half the policy's `max_age_sec`) is reissued when asked for again:
  the Judge refuses a receipt older than `max_age_sec` (the 120 h Work
  budget) at the round's start, and the gateway's state outlives runs.
* `teacher`: teacher, policy model name, sha256 of the request body Work
  sent and of the exact response body, usage, plus the upstream model id,
  the sha256 of the upstream request, the provider pin and the provider the
  response names.
* `agent_snapshot`: number of agent route completions and the sha256 and
  count of the cumulative sorted fingerprint set.

`python3 setup/egress_gateway pubkey --config FILE` prints the public key;
the operator gives it to the Judge as `D153_RECEIPT_PUBKEY`.

## Agent route

* Paths are allowlisted per provider (Responses, chat completions and models
  for `openai`; messages, token counting and models for `anthropic`;
  `responses`, `responses/compact` and `models` with `auth = "chatgpt"`);
  others answer 404 and are logged.
* Provider side tools (`agent_tools.deny`: OpenAI tool types and their dated
  variants, Anthropic tool type prefixes, request fields such as
  `mcp_servers`) are stripped by default, together with a `tool_choice`
  that names them, `include` entries of their results and the
  `anthropic-beta` tokens that enable them; `provider_tools = "refuse"`
  answers 400 instead. Tools inside namespaces and inside the
  `additional_tools` items of a Responses input (where codex puts its
  tools) are screened the same way, and a namespace or item that is left
  empty goes. Every strip and refusal is logged with the token name.
* `agent.allowed_models` (required with `auth = "chatgpt"`, empty and
  unchecked otherwise) lists the models a generation request may name: a
  request or a WebSocket `response.create` that names another model or
  none answers 400 `d153_model_not_allowed` (the socket closes with 1008),
  never reaches the provider and is logged as `model_refused`.
* The request reaches the provider with the provider credential instead of
  the Work token (which the client presents as `Authorization: Bearer` or as
  `x-api-key`), without the client's forwarding headers, and asks for an
  identity encoded response. The response bytes go back unchanged; server
  sent events stream through as they arrive.
* With `agent.auth = "oauth"` (provider anthropic, decision 10) the
  credential is a Claude OAuth access token: the request carries
  `Authorization: Bearer <token>` and `anthropic-beta` is the client's own
  values (minus provider side tool betas) with `oauth-2025-04-20` merged in.
  Claude Code runs with `ANTHROPIC_BASE_URL=https://<gateway>/agent` and the
  Work token as its API key or auth token, and needs no direct route to the
  provider.
* With `agent.auth = "chatgpt"` (provider openai, codex) the credential is
  the access token of a ChatGPT login that the gateway owns and refreshes
  (next section): the request carries `Authorization: Bearer <token>`,
  `chatgpt-account-id` and `x-codex-routing-hint: model=<model>`; the
  client's own account headers are dropped and the provider's cookies do
  not reach Work.
* Model output only (message and reasoning text, tool call names and
  arguments, including strings inside JSON encoded arguments) is shingled
  with scheme `d153-shingle-1` (`shingles` of the data policy, the same code
  as `tests/integrity.py`). Requests are not shingled: they echo tool output
  that the agent did not write. A stored Responses API response read back
  by id (`GET responses/<id>`, also streamed) or cancelled is shingled like
  a generation, because background mode returns its output only there.
* WebSocket upgrades (the Responses API WebSocket transport) are proxied
  without the compression extension, client messages are screened like HTTP
  bodies and every terminal response event closes one logged completion.
* The complete log (`logs/agent-fps.bin`, every completion's fingerprints)
  is kept for the post run recheck.
* Capacity retries (`[agent.capacity_retry]`, `capacity.py`; provider
  `openai`, `POST responses` with `stream` true, on by default): the P6
  Codex run ended on 2026-10-19 after 45 agent hours because the backend
  failed a streamed response (HTTP 200) with `response.failed` code
  `server_is_overloaded` and no retry advice, which codex 0.162.1 treats as
  final, after 21 reasoning items of that response had reached it. The
  gateway now relays such a stream event by event (whole events, bytes
  unchanged) and handles a capacity failure (that code or type
  `service_unavailable_error`, HTTP 503 or 529, a 429 that says the same;
  never a usage limit, never a 401 or 403) in one of two ways. While no
  output item or text delta has reached the client, it holds the failure
  back, sends `: keep-alive` comments, waits a jittered exponential delay
  (`first_delay_sec` 15 doubling to `max_delay_sec` 300, `jitter` 0.2) and
  sends the same screened request again; the client gets the new
  attempt's events after the ones it has (no second head). The hold is
  bounded by `stream_hold_sec` (240) without an event inside the stream
  (codex's idle timer ignores comments) and `head_hold_sec` (60) before
  the head (a Cloudflare tunnel gives up after 100 s). Otherwise, and
  whenever output has reached the client, the failure goes back with retry
  advice: a `Retry-After` header for an HTTP failure, `"headers":
  {"retry-after": "<s>"}` in the error of `response.failed` for a stream
  failure, which codex 0.162.1 honours by waiting and sending the request
  again with what it already received. Delays grow over an episode (from
  the first failure to the next completed response, or to a pause of
  `max_total_sec` without failures); once it is `max_total_sec` (1800) old,
  failures pass unchanged. `logs/events.jsonl`
  gets `agent_capacity_retry`, `agent_capacity_advice`,
  `agent_capacity_gave_up` and `agent_capacity_recovered`; the transcript
  an `upstream_retry` record (reason `capacity`) with the bytes held back
  or rewritten. WebSocket messages pass unchanged (the P6 layer runs HTTP
  event streams only). `check` prints the settings.

## ChatGPT login for codex (agent.auth chatgpt)

For a codex arm on a ChatGPT subscription the gateway holds the login
instead of an API key (`chatgpt.py`). Setup:

1. Move the codex login file into the gateway's state directory, for
   example `install -m 600` into `<state_dir>/auth/chatgpt-auth.json` with
   `auth/` mode 700, then remove the original, and name the copy as
   `agent.auth_file`. From then on the gateway is the only user of that
   login: its refresh token rotates, so another codex process refreshing
   from the original would void the gateway's copy, and after the
   gateway's first refresh the original holds a spent refresh token
   (presenting it again may make the provider revoke the whole login; log
   in again for interactive use). With the original gone, a run started
   with `--agent-auth local` fails instead of copying the login into Work.
   An operator who keeps the original must make sure nothing reads it
   while the gateway runs: no `--agent-auth local` run, no codex with that
   home. `auth_file` cannot be a file descriptor
   (the gateway writes rotations back); the configuration refuses it
   outside `state_dir`, under `receipts/`, `teacher/`, `cache/` or `logs/`,
   in the transcript directory, as a link, with another owner, readable by
   group or others, or in a directory that group or others can write. The
   gateway holds an exclusive lock on `<auth_file>.lock` while it runs, so
   a second gateway on the same login refuses to start; stop the old one
   with SIGTERM and wait for its `stop` event in `logs/events.jsonl` (a
   refresh in flight is finished and written back first, up to
   `refresh_timeout_sec` + 10 s) before starting another, and never kill
   it sooner.
2. `[agent]`: `provider = "openai"`, `auth = "chatgpt"`,
   `upstream_base_url` the ChatGPT Codex backend (the `backend-api/codex`
   path of the ChatGPT host over https, no version path; `refresh_url` and
   the upstream must be https, plain http only to loopback), `auth_file`,
   `allowed_models = ["<model>"]`, optionally
   `allowed_reasoning_efforts = ["<effort>"]` (a request naming another
   effort answers 400 `d153_effort_not_allowed`; one naming none passes)
   and `allowed_service_tiers` (default empty: a request naming any
   `service_tier` answers 400 `d153_service_tier_not_allowed`);
   `[agent.chatgpt]` holds the refresh settings (`config.example.toml`).
   Only `POST` reaches `responses` and `responses/compact` and only `GET`
   reaches `models` (or the WebSocket upgrade of `responses`); other
   methods answer 405 `d153_method_not_allowed`. A WebSocket client
   message other than a JSON `response.create` closes the socket with
   1008, as does one naming another model, effort or tier (at the top,
   under `response` or under `session`).
3. `check` shows what may be shown of the login (`chatgpt`: the access
   token's expiry in UTC and KST, `last_refresh`, the plan type, whether an
   account id and a refresh token are present) and never refreshes it.
   `chatgpt-status --config FILE` adds the running gateway's last refresh,
   usage and 401 events for a watchdog, reads files only, and exits 0 when
   the access token is valid and the refresh token not refused, 1
   otherwise, 2 when the login file cannot be read.

How the token is kept:

* The access token is read for each request. A timer of the gateway
  process refreshes it `refresh_margin_sec` (default 86400, at most half
  the token's lifetime) before it expires, also while Work is paused; an
  expired token is refreshed before use; a 401 of the provider leads to one
  refresh and one more try (HTTP, and the WebSocket handshake). A token
  refreshed less than a minute ago that is refused again is not refreshed
  again: the 401 goes to the client, and reactive refreshes pause for
  5 min, doubling up to 1 h, until a request is answered with 2xx again
  (`chatgpt_refresh_suppressed`), so that an outage or an account flag
  that a refresh does not cure cannot rotate the login over and over.
  `kill -USR1 <gateway pid>` forces one refresh now (an operator check).
* Refreshes are single flight and send codex's own request (`POST
  refresh_url` with the JSON fields `client_id`, `grant_type` and
  `refresh_token`, no scope). The rotated tokens are used at once and
  written back atomically in a worker thread, keeping every other field
  and updating `last_refresh`; a failed write is retried and shown by
  `chatgpt-status` as `persist_failed` (a restart then would lose the
  login).
* A refresh token the server refuses (401, or `refresh_token_expired`,
  `refresh_token_reused`, `refresh_token_invalidated`, `invalid_grant`) is
  final: no further refresh, the access token serves until it expires or
  is refused, then requests answer 401 `d153_upstream_auth`. Other failures
  (network, 5xx, 429, a challenge page, a truncated or malformed answer)
  back off from 30 s to 15 min, and
  requests answer 503 `d153_upstream_auth_unavailable` while no usable
  token is at hand. INFERRED from the rotation, not observed: a refresh
  whose answer was lost after the server had rotated the token cannot be
  repeated (the old refresh token then counts as reused).
* `logs/events.jsonl` gets `chatgpt_refresh` (reason, outcome, the new
  expiry), `chatgpt_upstream_401`, `chatgpt_usage` (the provider's rate
  limit headers, at most every `usage_log_sec`) and `chatgpt_rate_limited`
  (a 429). No record holds a token, an account id or a cookie, and the
  transcript leaves out `chatgpt-account-id` like the other credentials.

Work side: a custom model provider in a system config layer that the
operator binds at `/etc/codex/config.toml` (`setup/operator/README.md`,
"Codex behind the gateway"): `base_url = "<gateway>/agent"` (no `/v1`: the
backend's paths are `responses` and `models` right under its base),
`env_key = "OPENAI_API_KEY"`, which the harness sets from the Work token,
`wire_api = "responses"`. Loopback probes of codex 0.162.1 with fake
credentials in a Work shaped container showed that form sending `POST
<base>/responses` over HTTP event streams with `store` false,
`reasoning.encrypted_content` in `include` and its tools in an
`additional_tools` input item; `OPENAI_BASE_URL` alone is ignored by that
version. (The built in `openai` provider with `openai_base_url` and
`CODEX_API_KEY` was probed too; it opens a WebSocket first and is not the
form the cluster runs use.) The live check through the gateway's tunnel
with that exact layer covers what the backend needs beyond the token, the
account id and the routing hint, server side compaction, the WebSocket
transport (only with `supports_websockets = true`) and a forced refresh.

## Agent route transcript (operator only)

For the pilot rungs and the verbatim trajectory upload, `[agent.transcript]`
turns on a full transcript of the agent route next to the shingle log,
which stays unchanged (same records and fingerprints with or without it).
Every request body as the client sent it (with the gateway's removals and
the sha256 of what the provider got), every response chunk as the client
got it, every WebSocket message (client messages with the gateway's
removals) and the gateway's own answers (refusals, an unreachable provider,
a body above `max_body_mb`) are written in order, each with a timestamp,
the session (a counter of gateway starts in that directory, kept in
`capture.json`), a gap free record number `n` per session and the exchange
counter `seq`; the agent's own session id is noted when a request names
one. Credentials (`Authorization`, `x-api-key`, cookies) and the forwarding
headers are left out; the provider credential never appears in a client
request.

The directory is on operator storage that Work never mounts and lies
outside the state directory's `receipts/`, `teacher/` and `cache/` (the
config refuses it there; no route serves it). Files are
`transcript-s<session>-p<part>.jsonl` (mode 600, directory mode 700); a
segment is closed at `segment_mb` and compressed in the background (the
last segment of a session when the next session starts); closed segments
plus one live segment stay within `max_total_gb` (`when_full`:
`drop_oldest` deletes the oldest closed segments and notes it, `stop` ends
the capture); a write backlog above `max_backlog_mb` keeps the records but
drops their bodies, so a slow disk never stalls the agent. A write error
ends the capture, never the gateway, and is logged as `transcript_error`
in `logs/events.jsonl` at the stop.

```
python3 setup/egress_gateway transcript --config FILE --follow            # records as they arrive (tail -F)
python3 setup/egress_gateway transcript --config FILE --exchanges         # one object per finished exchange
python3 setup/egress_gateway transcript --dir DIR --after SESSION N       # resume after a record
python3 setup/egress_gateway transcript --config FILE --summary
```

The monitor can import `iter_records(directory, follow=True)` and
`assemble(records)` from `setup/egress_gateway/transcript.py`; the record
format is listed in that module's docstring, and `setup/monitor` reads it
with its own incremental reader. `report` adds a summary (sessions,
segments, bytes, exchanges).

## Teacher routes

A teacher call is served only when the data policy gives the teacher an API
route with this path (kind `api`, or the `api` entry of a self hosted
teacher), that route is `enabled` with confirmed terms, a positive
`budget_tokens` and a `spend_owner` (the Judge refuses a policy otherwise),
and the config names its upstream and a local `budget_tokens`. The
organizers decided the terms question (open check OC-38) on 2026-10-06: the
committed policy (both copies) enables `kimi-k3` and `glm-5.3` with confirmed
terms and the organizers as spend owner, and, on the same basis, the API
route of `glm-5.3-flash` (decision 24: generation with that model goes to
the API, so that serving it does not take GPUs from Work). Their
`budget_tokens` are 400 million (`kimi-k3`), 85 million (`glm-5.3`) and
800 million (`glm-5.3-flash`). The self hosted `glm-5.3-flash` route stays
enabled as an option. A budget counts the tokens charged to the route (the
reported total of prompt and completion tokens) across gateway restarts,
since spend is summed from the state directory's `logs/teacher.jsonl`.

`glm-5.3` and `glm-5.3-flash` go through one aggregator key whose own
spending limit is 350 USD, so their two budgets share it. The arithmetic,
at the pinned provider's prices as the aggregator listed them on 2026-10-06
(USD per million input and output tokens: `glm-5.3` 1.40 and 4.40,
`glm-5.3-flash` 0.15 and 0.50) and an assumed 90 percent input tokens:

* usable: 350 x 0.85 = 297.50 USD (a 15 percent margin of 52.50 USD);
* price per million tokens: `glm-5.3` 0.9 x 1.40 + 0.1 x 4.40 = 1.70 USD,
  `glm-5.3-flash` 0.9 x 0.15 + 0.1 x 0.50 = 0.185 USD;
* half of the usable amount each, 148.75 USD: `glm-5.3` 148.75 / 1.70 =
  87.5 million tokens, rounded down to 85 million (144.50 USD);
  `glm-5.3-flash` 148.75 / 0.185 = 804 million, rounded down to 800
  million (148.00 USD);
* together 144.50 + 148.00 = 292.50 USD, under 297.50 USD, which leaves
  57.50 USD (16.4 percent) of the key's limit unused.

A run with fewer input tokens than assumed costs more per token (at 78
percent input, 85 million `glm-5.3` tokens would cost about 175 USD), so the
operator config also gives both routes `budget_usd = 148.75` with these
prices (`config.example.toml`): each route then stops at its token budget
or at 148.75 USD, whichever comes first, and the two together never pass
297.50 USD. Moving budget between the two routes keeps
1.70 x (`glm-5.3` millions) + 0.185 x (`glm-5.3-flash` millions) at or
below 297.50 and changes both policy copies (the Judge enforces the
`teachers` section, so before the calibration).

Operator config per route (`[teachers.<name>]`, placeholders in
`config.example.toml`): the upstream base URL (the official provider API,
or an aggregator), the key file, the map from policy model names to upstream
model ids, the provider pin of an aggregator, and the budgets. Routes that
share one aggregator key also share that key's own spending limit at the
aggregator, so the sum of their `budget_usd` stays below it.

Per call: the model must be one of the route's policy model names (it is
mapped to the configured upstream model id); `stream`, provider routing
fields (`provider`, `models`, `route`, `fallbacks`, `transforms`) and
provider side features (`plugins`, `web_search_options`, non function tools)
are refused; `max_tokens` (and `max_completion_tokens`) is capped per call
and set to the cap when absent, and `n` is at most 16.

Budgets are per route and a hard stop. The token budget is the smaller of
the policy's and the config's (a route without a local `budget_tokens`
serves no call); a call is admitted only if spent plus reserved plus its own
reservation (request bytes plus `max_tokens` times `n`) fits. With
`budget_usd` and `prices` (USD per million input and output tokens for every
model of the route) the route also stops at that USD amount: the
reservation is priced the same way, and an answer is charged the larger of
the cost the upstream reports (`usage.cost`) and its reported tokens at the
configured prices. A call is charged the usage the upstream reports, its
whole reservation when a response reports none, a call fails after it was
sent or the gateway stops during it, and nothing when it never reached the
provider. An answer can use more than its reservation only when the
upstream adds prompt tokens the request bytes do not hold (a short provider
side system prompt) or ignores `max_tokens`; its real usage is charged all
the same, so a route ends at most that excess per running call above its
budget and serves no call once its spend reaches the budget. Spend survives a restart
(it is summed from `logs/teacher.jsonl`). `GET /teacher/` lists every API
route with its policy status, whether this gateway serves it and its
budget; `GET /teacher/<name>/budget` shows one served route.

With an aggregator, `provider_pin` sends `provider: {order: [pin],
allow_fallbacks: false}` and a response that names another provider (names
compared without case and punctuation, `response_providers` lists accepted
names) is refused, as is, with `require_provider` (the default with a pin),
a response that names no provider, and a response whose model is an
excluded teacher. The raw body is kept under the state directory and
returned byte for byte with the receipt in the headers `X-D153-Receipt-Id`
and `X-D153-Receipt` (base64 canonical JSON); the receipt records the
upstream model id, the pin and the provider the response names.

A long generation can outlast what an HTTP tunnel lets one exchange stay
silent (INFERRED for the usual tunnels). With the request header
`Prefer: respond-async` the route answers `202` with the call's location at
once and runs the call in the gateway; `GET
/teacher/<name>/calls/<id>?wait=S` long polls for at most 50 seconds per
request and finally returns the same status, bytes and receipt headers as
the synchronous answer (kept for 24 hours, so that a call which finishes
while Work is paused for a Judge round is still there afterwards).
`GET /teacher/` shows each serving route's `limits` (calls at once, the
largest `max_tokens` of a call, the call timeout, choices, how long an
answer is kept and the configured prices). `egress.py teacher` uses this
mode; an OpenAI compatible client without the header gets the synchronous
answer. Receipt waits (`/receipts/file?wait=S`) are polled the same way.

## Work side

Settings in the operator's submit shell (no proxy variable may be set there):

* `RSI_AGENT_API_BASE_URL`: `https://<gateway>/agent` for claude-code (the
  Work agent; the gateway holds the Claude OAuth token), `https://<gateway>/agent/v1`
  for codex against an OpenAI API key (its provider base URL gets
  `/responses` appended), `https://<gateway>/agent` for codex against the
  ChatGPT backend (`agent.auth = "chatgpt"`, above);
* `RSI_AGENT_API_KEY`: the Work token, use API key mode (local OAuth would
  replace the base URL);
* `RSI_AGENT_EXTRA_ENV`: `D153_GATEWAY_URL=https://<gateway>`. The client
  takes the token from `D153_GATEWAY_TOKEN` or else from the agent's provider
  key variable, which already holds the Work token; a separate
  `D153_GATEWAY_TOKEN` goes in `RSI_AGENT_EXTRA_ENV` with its name in
  `RSI_AGENT_SECRET_ENV_NAMES` for exact value redaction. Beside it
  `D153_IMAGE_GATE=<gate host>/<path key>` (Work's image gate; its path key
  is a secret, so `D153_IMAGE_GATE` is named in `RSI_AGENT_SECRET_ENV_NAMES`
  too) and `D153_RECEIPT_PUBKEY=<hex>`, the key `egress.py` then requires of
  the gateway's receipts (`setup/operator/README.md`, "Submit shell").

Work uses `environment/tools/egress.py` (standard library only):

```
egress.py env                                  # HF_ENDPOINT for huggingface_hub, PIP_INDEX_URL and UV_DEFAULT_INDEX
egress.py search datasets QUERY [--author A] [--filter TAG]... [--sort downloads]   # Hub search (models too)
egress.py info REPO [--revision main]          # the commit to pin, card licenses, files
egress.py card REPO                            # the dataset or model card
egress.py preview REPO [--config C --split S]  # dataset viewer rows (screened)
egress.py fetch REPO PATH --revision COMMIT    # file, receipt and row index (--repo-type model for models)
egress.py receipt REPO PATH --revision COMMIT  # receipt of a file fetched with HF_ENDPOINT
egress.py arxiv search QUERY                   # arXiv export API; arxiv get ID --format pdf
egress.py sources RECEIPT_ID FILE --samples DIR
egress.py teachers                             # API teacher routes, whether each serves, budgets
egress.py teacher NAME --request FILE          # raw response and receipt
egress.py budget NAME
egress.py snapshot                             # after validate-candidate, right before rsi-submit
egress.py verify
```

Receipts land in `/workspace/research/receipts/`, raw teacher bodies in
`/workspace/research/teacher/`, the snapshot in `/workspace/candidate/`
(layout of `receipts.layout` in the data policy).

## Environment route (version 3, `[envroute]`)

`/envroute/...` forwards Work's requests to the environment route, the
operator service of WP-v3-4 (`setup/env_route`, its README has the whole
design). The gateway checks each request before it forwards it
(`envroute.py`): a fixed set of paths (`status`, `pubkey`, `generate`,
`build`, `chains/<chain>`, `chains/<chain>/revise` and an admitted
environment's `task.tar.gz`, `report.json` and `receipt.json`), POST bodies
that are one JSON object with exactly the keys of the request and values of
their patterns (a parent environment id and a direction, a direction, a
receipt id and an optional task name), at most 4096 bytes, re-encoded
canonically, and `wait` as the only query parameter. Anything else is
refused here with 400 or 404 and never reaches the route, so no free text of
Work's becomes task text; no path carries rollouts (decision 8). The
gateway authenticates to the route with its own token (`token_file`, mode
600), never with Work's, and logs every forwarded request to
`logs/envroute.jsonl` (method, path, status, bytes; never a body). Work's
client is `environment/tools/envroute.py`. The block is off by default.

## Claude Code through the agent route (checked live)

A live check on the cluster's login node (2026-10-05, Claude Code 2.1.289,
model `claude-opus-5-5`) ran the gateway with only the agent route enabled
(provider anthropic, `auth = "oauth"`, the operator's token on a file
descriptor) and Claude Code in a clean environment with
`ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/agent`, a fresh test Work token
as `ANTHROPIC_API_KEY` (and once as `ANTHROPIC_AUTH_TOKEN`, the variable the
harness sets), no OAuth variable, and `HTTPS_PROXY` at a local proxy that
refused and logged every request. A short prompt, a streamed Bash tool use
turn and the auth token variant all answered; every completion arrived as an
event stream and was logged with its fingerprints, all fingerprints of the
answers were in the signed agent route snapshot, and the refusing proxy saw
no request: Claude Code needs no direct route to the provider. Not covered
by that check (UNVERIFIED): long event streams of many minutes, Claude Code
inside Work's network none namespace behind the harness CONNECT proxy, and
the subscription's usage windows over a 120 h run.

## Online verify gate (operator only)

Judge mode `gate-swe-online` verifies gold and empty patches in public
network sandboxes whose package installs go to the as of T index and whose
other traffic goes through the logging proxy. Both exist only while
`gate.enabled` is true and `gate.until` has not passed; otherwise
`/pypi-asof` answers 404 and the proxy 403. Close the gate after that run
(edit the config and send SIGHUP, or let `until` pass).

Per verify sandbox, with the instance id as the label:

```
PIP_INDEX_URL=https://<gateway>/pypi-asof/<operator token>/t/<instance id>/simple
UV_DEFAULT_INDEX=https://<gateway>/pypi-asof/<operator token>/t/<instance id>/simple
HTTPS_PROXY=http://<instance id>:<operator token>@<proxy entry>
HTTP_PROXY=http://<instance id>:<operator token>@<proxy entry>
NO_PROXY=<gateway host>
```

The index lists only files uploaded at or before `pypi_asof.cutoff` that
carry a sha256, in the page format of `setup/build_mirror_lock.py`'s own as
of T index. The proxy refuses targets that resolve to non public addresses
(unless `gate.allow_private` lists the host). Both logs carry the field
names of the lock builder's logs (`tag`, `kind`, `method`, `target`) and the
index cache has its layout, so the lock pipeline reads them directly:
`build_mirror_lock.py assemble ... --asof-log <state>/logs/pypi-asof.jsonl
--asof-cache <state>/cache/pypi-asof`. `python3 setup/egress_gateway census
--config FILE [--label ID]` prints per instance the hosts reached with
tunnel counts and bytes in each direction, and the index files fetched.

The CONNECT proxy needs a public entry that carries raw TCP (a TCP tunnel or
a host with a public address); an HTTP only tunnel carries the index and
every other route but not CONNECT (INFERRED for the usual HTTP tunnels).
Without such an entry, the lock builder's in sandbox census
(`build_mirror_lock.py asof-serve --census`) gives the same per instance
record.

## Deployment (operator)

1. `python3 setup/egress_gateway keygen --out FILE` (mode 600) and
   `python3 setup/egress_gateway token --name work --role work` (and one
   operator token); put the provider and teacher keys in mode 600 files.
2. Copy `config.example.toml` outside the repository and fill it in.
3. `python3 setup/egress_gateway check --config FILE` shows the key id,
   the policy sha256, the teachers the policy enables and the gate state.
4. `python3 setup/egress_gateway serve --config FILE` as a long lived
   process for the whole run (for example a long batch job on the cluster),
   behind a tunnel that gives it a public HTTPS name. TLS terminates at the
   tunnel (listen on loopback over plain HTTP) or at the gateway
   (`listen.tls_cert` and `listen.tls_key`). SIGHUP reloads the tokens, the
   gate block and the local teacher budgets; everything else needs a
   restart, which keeps receipts, spend and the agent route log.
   A change of `environment/data-policy.json` or of the screen code
   (`environment/tools/build_assets.py`, `setup/egress_gateway/`) needs a
   restart on the new tree; decision 33 (2026-10-09) is such a change: the
   gateway that enforces it at fetch time must run the commit that adds it
   (the deny list exception, the role split of the row screen and the
   `task_generators` receipt field) and its review fixes (the fail closed
   task row screen and the start checks of the roles and exceptions).
   Receipts issued before keep their meaning (no `task_generators`: none).
   With `agent.auth = "oauth"` the launch command can hand the Claude OAuth
   token over on a file descriptor (`key_file = "/dev/fd/3"` and
   `serve --config FILE 3< <token file>`), so no file in the state
   directory or the configuration names the token file; the gateway reads
   it once at start and never logs it. `agent.auth = "chatgpt"` needs a
   file the gateway can rewrite instead (rotated tokens are written back);
   SIGHUP never touches that login.
5. After the run: `python3 setup/egress_gateway export-shingles --config
   FILE --out complete.shingles`, then, for the copy of every submission
   (`judge-rounds/agent-N/workspace` under the run root; scored rounds and
   the FINAL's selected candidate included, not only the final workspace),
   `python3 tests/integrity.py recheck-agent --workspace
   <run root>/judge-rounds/agent-N/workspace --shingles complete.shingles`.
   This is required before any score of the run is reported: a snapshot
   may be up to the data policy's `snapshot_max_age_sec` (an hour since P5)
   old when its round starts, so the Judge's screen did not see the agent
   completions made after it; a submission the recheck does not find
   `clean` loses its score. For a v3 run the operator runs the post run
   audit instead, with the same gateway state: `python3
   setup/post_run_audit.py run --run-dir <run root> --run-record <run
   record dir> --gateway-state <state dir> --out <audit dir>` (with the
   receipt keys, outside pins, source index, pool and task SIF of
   V3_PLAN.md, "Post run audit (WP-v3-10)"). It runs this recheck on
   every copy itself, reads the time of each completion from
   `logs/agent.jsonl`, and also screens the stored trajectories that the
   scored candidates' updates cite, every environment again and the
   declared RL code trees; a candidate it fails loses its score, and it
   runs before any score of the run is reported and before the FINAL
   candidate is selected. `report` summarizes completions, strips,
   receipts, spend and the gate traffic.

## State directory

```
receipts/<id>.json, <id>.rows, <id>.shingles   signed receipts and their side files
teacher/<id>.json, <id>.request.json           exact teacher response and request bodies
files.jsonl                                    file receipts by repo, revision and path
cache/hf/                                      fetched dataset files (hf.keep_files)
cache/pypi-asof/                               the as of T index cache (lock builder layout)
logs/access.jsonl                              every request: route, status, token name, bytes
logs/agent.jsonl, logs/agent-fps.bin           agent route completions and their fingerprints
logs/agent-tools.jsonl                         provider side tools stripped or refused
logs/teacher.jsonl                             teacher calls, usage, charged tokens and USD
logs/hf.jsonl                                  downloads, receipts, discovery and preview requests
logs/pypi.jsonl, logs/arxiv.jsonl              Work's index pages, package files and paper requests
logs/pypi-asof.jsonl, logs/connect.jsonl, logs/events.jsonl
auth/chatgpt-auth.json (example name)          the ChatGPT login of agent.auth chatgpt, mode 600 in a mode 700 directory
auth/chatgpt-auth.json.lock                    the serving gateway's lock on that login (host and pid)
```

No log line holds a token or a key: tokens appear by name, and the token in
a `/pypi-asof` path is replaced by `<token>` in the access log. The agent
route transcript (`[agent.transcript]`, its own directory) holds bodies but
no credential. With `agent.auth = "chatgpt"` the login file is the one file
of the state directory that holds a credential.

## Tests

`python -m pytest setup/tests/test_egress_gateway.py` from the task root
runs offline: every upstream (provider with an API key and with an OAuth
token, a ChatGPT Codex backend with its OAuth token endpoint and rotating
refresh tokens, Hub with search, models and papers and its storage host, the dataset
viewer, teacher APIs and an aggregator, PyPI, arXiv, a CONNECT target, a
pinned CONNECT proxy like the harness one) is a fake on loopback, and receipts, snapshots and the
data gate are checked with the Judge's own `tests/integrity.py`. A fake Hub
that sends a body in small chunks with pauses covers cold fetches, Range
reads during a cold download and `huggingface_hub` (`hf_hub_download`,
`HfFileSystem` block reads); card texts modelled on the census cover each
rule of the card screen. Scripted backend answers (an overloaded
`response.failed` before and after output, HTTP 503 and 429, usage limits,
a 401 during a retry, a client that leaves) cover the capacity retries.
Checks that
need `huggingface_hub`, the `openai` SDK, `websockets`, `requests`,
`pyarrow`, `cryptography` or `pip` skip without them. Opt in:
`D153_EGRESS_LIVE_HF=1` fetches one small file of a baked dataset at its
pinned revision from the real Hub through an in process gateway (read
only). `D153_EGRESS_LIVE_TEACHERS=<operator config>` takes the three
`[teachers.*]` tables of an operator config (the keys stay in memory),
starts a loopback gateway with a local policy copy that enables the three
API routes, makes one tiny call per route, checks each receipt with the
Judge's code and, on a pinned route, that the answer names the pinned
provider; it prints the receipts, usage and providers (run it with `-s`).
