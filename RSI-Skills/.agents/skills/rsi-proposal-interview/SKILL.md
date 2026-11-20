---
name: rsi-proposal-interview
description: Interview a contributor to define a Science task within the shared intake boundary, refine its question and verification, save a Benchmark proposal or a Discovery proposal with its six-block contract, and submit the confirmed proposal to OpenRSI-X Discussions by default. Use shared task-intake first when domain or model-training answers are missing.
---

# RSI Proposal Interview

Turn a contributor's idea into a proposal they understand and own. This skill
develops the scientific question and its verification with the contributor, then
directly writes one `proposal.md` in the selected route’s format in the same
conversation. For science selected by task-intake, submit that confirmed document to `OpenRSI-Foundation/OpenRSI-X` Discussions by default; an explicit
local-only instruction overrides this. Proposal authoring and submission are part
of this skill, not a separate Agent or contributor step. It does not create a Harbor task or
launch research. If loaded through an installed symlink, resolve this SKILL.md
to its real path before following repository-relative links.

Spend most science-interview effort jointly formulating the most important
scientific question within the contributor's intended area and the verification
that would establish its solution. Research, dialogue and revisions should develop
these together: why this question matters, what exactly must be resolved, and what
results, evidence and checks would justify saying it is resolved within scope.
The Agent brings source-backed formulations and concrete verification proposals;
the contributor supplies judgment and corrections. Other schema fields support
this central work and are filled in briefly once it is clear.

Keep verification centered on resolving that question. Leave room to explore
connections across theories or fields and new insights or uses elsewhere, even
when those broader possibilities cannot yet be strictly verified. Treat them as
optional research directions, not automatic target claims, rubrics or completion
conditions; preserve any connection that is itself part of the agreed core goal.

## Installation dependencies

Install this interview with the sibling `task-intake`, `proposal-agent`,
`science-task-agent`, `harbor-task-agent`, `task-validation` and `harbor-task-validator` skills. Its routing and schema
references use those packages; it is not a standalone copy of their procedures.

## Shared task intake

Before identity, repository research, scientific intake or onboarding, follow the
sibling [task-intake](../task-intake/SKILL.md). It owns the domain question,
training definition, answer order, routing matrix and Discussion destination.
When invoked directly, use it to ask only unanswered questions. A handoff
`Task intake: Domain = <ID>; Involves model training = <Yes or No>` carries
contributor-confirmed answers; do not ask them again. If the sibling is missing,
report the missing dependency and stop rather than inventing a local route.

Continue the science interview only for `AI4Sci` with `No`. All other pairs
follow the intake's `proposal-agent` route and its own authoring and publication
workflow under the contributor's existing authorization. Carry the original
question, sources, explicit user constraints, confirmed decisions and unresolved
choices across a handoff; do not impose this Science branch's constraints on
General. A Science task with training retains its scientific intent and label.
If a later answer changes the domain or crosses the intake training boundary, revisit the changed
intake answer and route again without discarding unaffected confirmed work.

For new Science proposals routed here by task-intake, use **OpenRSI-Foundation/OpenRSI-X,
Ideas**, whether invoked directly or reached through shared intake. Record the
two intake rows in the proposal's opening metadata table; these are proposal
metadata, not track/training fields in the six-block science contract. An
explicit local-only instruction still overrides publication.

Do not restart the interview when an approved proposal is supplied for generation. Preserve the approved source bytes; use `science-task-agent`.
Existing Discussion imports retain their source URL and content hash; importing
is not permission to repost or dispatch.

## Conversation style: preserve the original proposal-agent rhythm

The following interview rhythm and science rounds govern the Science branch. After a General handoff, `proposal-agent` owns its staged
onboarding and reference loading. Do not run both onboarding sequences or
repeat the shared intake questions.

Use plain final-chat questions, not structured question widgets, input-wait
tools, polling or an endlessly active turn. After a question, end the turn and
wait for the contributor. Silence is not an answer. Use the contributor's language
for interview questions, explanations and confirmations. Default the final
`proposal.md`, including its embedded contract values, and the
Discussion title/body to English unless the contributor explicitly requests
another delivery language. A non-English interview does not itself change this
default. Keep internal prompts and execution instructions in English unless
asked otherwise. Show the complete deliverables in their intended language
before final approval; a localized explanation may accompany them, but does not
replace them. Translation must preserve the confirmed scientific requirements,
resource decisions and unresolved choices. Do not automatically translate
existing proposals or Discussions.

After onboarding, share your current understanding and the relevant verified
evidence briefly, then ask the smallest unresolved question in the current
topic. Normally ask one question. Combine at most two closely related decisions
when this reduces work. Do not dump the schema or the full question list.
At problem formulation, output definition and evaluation design, invite the
contributor's own scientific reasoning before offering a draft or menu of options.
Reuse explanations already supplied; these are conversational openings, not three
extra rounds or required essays. If they are unsure or ask for help, offer
source-backed suggestions and distinguish them from confirmed decisions. Explain
options neutrally and use them to clarify rather than preselect the answer.

Maintain four internal distinctions: verified facts and sources; contributor
decisions; agent proposals; material unanswered choices. Do not expose this as
a form to fill. A direct unambiguous answer confirms that decision; do not add
a ritual second confirmation. A proposed scope change needs an explicit answer.
Final approval can confirm all remaining visible draft wording at once.
Reopen only decisions affected by new evidence or a correction.

Default to no submission-count cap; do not ask for one as a required intake
decision. Preserve an explicit user cap through the task handoff.

Ask the contributor for scientific intent, scope, what counts as a result,
permissions and resource commitments. Inspect sources, then turn their input
into a concrete scientific framing for review. File organization, identifiers,
syntax, dependency discovery and implementation mechanics are Agent work, not an examination for the user.
For both routes, jointly settle the scientific input scope, deliverables,
required evidence and whether the intended conclusion can be verified in the run
or needs outside confirmation. Before defining the evaluation, ask what final output
the contributor wants to receive and what it should establish, reusing any clear
answer already given. Follow the selected workflow to develop that output and its evidence
together; leave logistics to implementation.

Once the topic is known, actively search and read primary scientific sources;
do not limit research to materials the contributor already supplied. Follow the
[source research and contributor cross-check rules](references/source-research.md).
Bring the key findings and their links back in the relevant round, then ask the
contributor to check the scientific interpretation and material task choices.
This is a content check, not a request for permission to browse. It does not
replace the two routing questions or onboarding. For the research run,
Scientific Discovery permits public research by default. Benchmark Work permits public-source research by default while evaluator code, reserved tests and reference answers remain hidden. Record access in Round 4; clarify only unresolved task-specific permissions.
Judge access stays separate.

## Follow the selected route

Read [route selection](references/route-selection.md), reuse an explicit choice,
and show only its onboarding. Then read exactly one workflow:

- Scientific Discovery: [Discovery interview and authoring](references/discovery-workflow.md).
- Benchmark: [Benchmark interview and authoring](references/benchmark-workflow.md).

The selected workflow owns question order, evaluation design, proposal format,
review and implementation handoff. Shared source research, contributor language,
resource confirmation and publication rules remain applicable. Do not load the
other route's rubric/metric procedure as additional requirements.
