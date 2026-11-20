---
name: science-task-agent
description: Use when an approved Science proposal, supplied rsi-science-contract YAML or explicit scientific target must become a new self-contained RSI-Harness Harbor science task with a Scientific Discovery rubric Judge or a Benchmark verified-metric evaluator, or when its scientific rubrics must be drafted or revised. AutoResearch (AI4AI) proposals use harbor-task-agent.
---

# Science Task Agent

Read the approved proposal and select its route; preserve exact source bytes.
Use only the selected implementation workflow:

- Benchmark (`Science | Track | benchmark`): [Benchmark construction](references/benchmark-task.md).
- Scientific Discovery (`science_track: scientific_discovery`): [Discovery construction](references/discovery-task.md).
- Existing rubric-scored Benchmark: [existing rubric runtime](references/discovery-task.md), preserving its accepted hidden visibility and scoring.

Missing route requires clarification; never infer a scoring change from an old
task name. AI4AI uses harbor-task-agent. Both current Science routes require open
scientific targets. Return a changed scope or scientific decision for confirmation.

Each route owns its construction, template and review files. Both use this
skill's independently routed static validator and the sibling `task-validation`
code library. Technical references are loaded only where needed. Never change the sibling or bundled Harness to fit
a task. Task build does not authorize environment execution or research. Run
validation with the chosen backend's validator; preserve source and publication
authorization. Scripts/assets paths resolve from this skill directory.

Install the sibling `task-validation` package for shared task-file checks and compiler utilities.
