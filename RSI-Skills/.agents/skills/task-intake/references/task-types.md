# Task types

This file is the single list of task domains, training definitions, routes and
Discussion destinations. Both proposal skills use it through `task-intake`,
including when a contributor starts a proposal skill directly.

## Domains

Ask the contributor to choose exactly one domain from this table. Show the
display name and description of each entry; record the ID.

| ID | Display name | Discussion label | Description |
| --- | --- | --- | --- |
| AI4AI | AI for AI | general task | Studying or improving AI capabilities, methods or systems, such as model architectures, training recipes, data pipelines, inference systems, and kernels. |
| AI4Sci | Science | science task | Answering a scientific question about a field outside AI itself, such as physics, chemistry, biology, materials, climate, or mathematics. Using AI as a tool is allowed but does not determine the domain. |

Accept explicit `AI4AI` or `AI for AI` as AI4AI, and explicit `Science`,
`AI4Sci` or `AI for Science` as AI4Sci, case-insensitively. The stored IDs remain
exactly `AI4AI` and `AI4Sci`. Unambiguous translations of these domain names in
the contributor's language also count as explicit answers. An ambiguous or mixed answer needs clarification;
do not infer a domain from the working directory or from using an AI tool.

The Discussion label is applied by the destination repository's bot from the
recorded Domain row. Skills never apply labels themselves. Science tasks keep
`science task` even when training routes them through the General pipeline.

## Routes

The second question is: does the task involve model training? Explain it in one
sentence in the contributor's language:

> Here, training means deep-learning training or work mainly devoted to training a model; ordinary scientific parameter fitting, calibration and GPU use alone do not count.

Use **Yes** for deep-learning training or fine-tuning, or when training a model
is the main research workload; use **No** otherwise. Calling a fixed pretrained
model is not training. If the workload is unclear, ask what would be trained and
its role in the research; do not invent a percentage cutoff. Reuse an explicit
answer already confirmed under this definition. These are routing answers, not a
ban on scientific fitting in Work or in the agreed verification procedure.

| Domain | Involves model training | Next skill | Discussion repository | Category |
| --- | --- | --- | --- | --- |
| AI4AI | Yes | proposal-agent | OpenRSI-Foundation/OpenRSI-Index | Task Ideas |
| AI4AI | No | proposal-agent | OpenRSI-Foundation/OpenRSI-Index | Task Ideas |
| AI4Sci | Yes | proposal-agent | OpenRSI-Foundation/OpenRSI-Index | Task Ideas |
| AI4Sci | No | rsi-proposal-interview | OpenRSI-Foundation/OpenRSI-X | Ideas |

`proposal-agent` uses the General pipeline: AI4AI rubric review, then automatic
task building. An AI4Sci task answering Yes under the definition above uses this pipeline too; it
still receives the `science task` label.

`rsi-proposal-interview` uses the Science pipeline, including Science review and
`science-task-agent`. It always proposes the X destination for new Science
proposals answering No under that definition, whether reached through intake or invoked directly.
It is bundled with this collection; `task-intake` stops if the selected skill is
absent. Routing does not activate a repository's bot: live intake also depends on
its configured enablement and discussion scope.

## Recorded rows

Every proposal skill reached through these routes records both answers as the
first two rows of its `Section | Field | Proposal` metadata table, before any
other row, exactly as:

```text
| Task Type | Domain | <ID> |
| Task Type | Involves model training | <Yes or No> |
```

For example:

```text
| Task Type | Domain | AI4Sci |
| Task Type | Involves model training | No |
```

Write the ID exactly as listed above and `Yes` or `No` exactly; add no other
text, formatting, or explanation to these cells. The domain row alone decides
the Discussion label; the domain and training answer together determine the
pipeline and destination. Benchmark includes these rows in its General-format proposal table; Discovery
places them before its embedded six-block contract. They are routing metadata,
not additional fields in the Discovery contract.
Existing proposals or Discussion imports keep their confirmed source and
contract; do not repost, dispatch, or rewrite them merely to apply this intake.

## Adding a domain

To add a vertical, add one row to the Domains table and one row per training
answer to the Routes table. A new domain may name its own Discussion label and
its own next skill. Also update the corresponding automation:

- **Label:** the destination bot's domain-to-label mapping must list the same ID
  and label, and a maintainer must create that label before it can be applied.
- **Pipeline:** each new route whose next skill is not `proposal-agent` needs its
  own entry in the destination's routing, review and generation workflow. Update
  the routing contract tests with that domain's answer pairs and destination;
  do not send an unsupported domain through General as a substitute.
