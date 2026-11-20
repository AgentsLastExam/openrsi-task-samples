# Recorded request sequences (WP17 fixtures)

Made by `setup/m1/fixtures_build.py` from one rig run (`manifest.json` names
the pins, the input hashes and the cases). `SHA256SUMS` covers every file.

Each `*.jsonl.xz` holds one JSON object per HTTP exchange, in arrival order:
`seq`, `method`, `path`, `version`, `headers` (pairs in arrival order),
`body_b64` and `body_sha256` (the raw request bytes), and `response` with
`status`, `headers`, `body_b64`, `body_sha256`.

* `openhands/client.jsonl.xz`: OpenHands SDK 1.17.0, set up by NeMo
  Evaluator `230c8411` (recipe system prompt and instruction template, the
  eight runtime patches, 200 iterations), talking to the NeMo Evaluator
  adapter proxy with the recipe chain. Paths carry the session prefix
  `/s/<id>/`; the per session request count is the proxy's turn count, so
  the records at turns 159, 160, 189, 190, 200 and 201 (the first 429
  `session_budget_exhausted`) are in `manifest.json` under `cases`.
* `openhands/upstream.jsonl.xz`: what that proxy sent to the stub model and
  the stub's vLLM 0.26.0 shaped answers.
* `terminus/client.jsonl.xz` and `terminus/upstream.jsonl.xz`: Terminus 2
  (Harbor 0.3.0 wheel, json parser, NeMo Evaluator patches) on one TB2.1
  task, with an early and a late 400 context error; after the late one the
  summary, questions and answers subagents run.
* `derived/system_variants.jsonl.xz`: synthetic variants of recorded
  requests (system content as a list or a string, two system messages),
  marked `derived: true` with their source record and transformation.
* `vllm-fidelity.json`: the stub checked against vLLM 0.26.0's own parser,
  protocol models and Starlette rendering, with golden bodies.

Token counts in `usage` and all timings come from the stub and are never
model numbers.
