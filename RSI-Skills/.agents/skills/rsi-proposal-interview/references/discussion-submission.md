# Submit the confirmed science proposal

For the Science branch selected by task-intake, the default destination is
[`OpenRSI-Foundation/OpenRSI-X` Discussions](https://github.com/OpenRSI-Foundation/OpenRSI-X/discussions).
Keep this destination when reached through shared `task-intake`, or when the
local checkout has another name or is a fork.
Use the existing **Ideas** category, looking up its current ID rather than
hardcoding a node ID. Other interview routes retain their handoff rules.

The proposal, the contract's natural-language content, and the Discussion
title/body default to English unless the contributor explicitly requests another
delivery language. Final review covers that exact rendering; do not translate or
rewrite it at posting time. Contributor-facing explanations may use their
language. This rule does not authorize translation of existing proposals or posts.

## Confirm the content once

Before requesting standard final confirmation and again before submission,
ensure the exact content passes the pre-publication completeness check in the
selected interview workflow, using common admission and that route’s policy.
If it fails, resolve the blockers before proceeding; prior publication approval
does not override completeness. At the final proposal review, show the
complete `proposal.md` including its embedded specification, Discussion title and
destination. Explain that final confirmation authorizes saving and submitting
that content by default and that the contributor can choose to keep it local.
Reuse explicit prior authorization and do not ask a second publishing question.
Broad-direction approval alone does not approve unseen evaluation criteria.
An explicit local-only/no-publish instruction overrides the default. An unfinished
draft stays local. Only a separate explicit request to share an unfinished draft
permits draft submission: label both the Discussion title and opening as an
incomplete draft, list the blockers, and say it cannot yet enter task implementation.
Do not offer draft publication as a workaround for completing the standard flow;
generic approval or "continue" is not this exception. Report draft sharing only,
never standard proposal completion, and keep blocker resolution as the next step.
Changing this skill never submits existing proposals retroactively.

Save and reread `proposal.md` before submission. Preserve its opening Task Type
metadata rows (`AI4Sci`, `No`) and the complete selected specification: Benchmark’s
Benchmark table or Discovery’s single canonical YAML contract
block. Publish the file verbatim as the Discussion body; do not append another
contract or duplicate its rubrics. Check the code fence preserves embedded fences.
The confirmed rendering must include every scientific condition and actual
validation status; retain Discovery’s `launch_ready` and verifier status. Resolve inaccessible required attachments
visibly; local paths are not GitHub-accessible attachments.

## Submit to the correct repository

Use an available GitHub connector or the GitHub CLI. Check existing authentication
and repository access when preparing submission, not as an interview admission
gate. Reuse the current account; never request pasted tokens or print credentials.
If access is missing, preserve the local document and report the concrete setup
needed. Do not silently switch accounts, repositories, Issues or pull requests.

Read the destination and category with GitHub GraphQL:

```graphql
query {
  repository(owner: "OpenRSI-Foundation", name: "OpenRSI-X") {
    id
    nameWithOwner
    hasDiscussionsEnabled
    discussionCategories(first: 100) {
      nodes { id name }
      pageInfo { hasNextPage endCursor }
    }
  }
}
```

Verify the repository identity, enabled Discussions and the Ideas category;
paginate if needed. A missing category or permission is a submission blocker,
not a reason to claim success or send the proposal elsewhere.

Use structured arguments for title and body. With `gh api graphql`, create a
JSON request file using a JSON serializer and pass it through `--input`; do not
interpolate proposal text into shell commands. The create operation is:

```graphql
mutation CreateScienceProposal($repositoryId: ID!, $categoryId: ID!, $title: String!, $body: String!) {
  createDiscussion(input: {
    repositoryId: $repositoryId,
    categoryId: $categoryId,
    title: $title,
    body: $body
  }) {
    discussion { id number url title body }
  }
}
```

Check GraphQL errors even if HTTP succeeds. Read the created Discussion back and
verify its destination, title and full body against the confirmed content before
reporting success. Record its repository, ID, number, URL, submitted title and body
hash in a small local receipt beside the proposal, outside the science contract. Return
the URL and local proposal path to the contributor.

## Revisions and failures

Reuse the receipt on resumed turns. Fetch the existing Discussion before editing;
after the contributor confirms a material revision, update that same Discussion
with `updateDiscussion`, passing its verified ID, title and body. Preserve remote
edits: compare both title and body with the receipt and reconcile any mismatch
before overwriting them. Refresh the receipt after verifying a successful update.
Do not create another Discussion for an ordinary revision.

After a timeout or ambiguous write result, check whether that exact submission
already exists before retrying. Match the repository, author, title and full body;
a similar title alone is not enough to bind or overwrite another Discussion.
If the outcome remains unclear, report it instead of repeatedly creating posts.
Authentication, service or body-size failures leave a saved local proposal with
submission pending; do not truncate the proposal or fabricate a URL.

Do not use the original `proposal-agent/scripts/proposal_session.py` for this
science submission: it targets `OpenRSI-Foundation/OpenRSI-Index` and its separate
task-preparation workflow. This science skill submits the proposal; it does not
post `/task` or `/reset`, poll for automatic task creation, upload session logs,
or start research. Continue to task implementation only when requested.
