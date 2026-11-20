"""Shared top-level proposal metadata parsing for intake and task validation."""
from __future__ import annotations
import re
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)[\r\n]*$")
def _markdown_parts(proposal: str) -> tuple[list[str], list[str]]:
    """Return top-level text and complete YAML fences, preserving YAML bytes.

    Matching the opening fence's character and minimum length prevents nested
    examples (including longer backtick and tilde fences) becoming intake data.
    An unclosed fence never exposes its contents as proposal metadata.
    """
    visible, contracts = [], []
    opening = None
    contents = []
    for line in proposal.splitlines(keepends=True):
        fence = _FENCE.fullmatch(line)
        if opening is not None:
            character, length, language = opening
            if (fence and fence[1][0] == character and len(fence[1]) >= length
                    and not fence[2].strip()):
                if language in {"yaml", "yml"}:
                    contracts.append("".join(contents))
                opening, contents = None, []
            else:
                contents.append(line)
            continue
        if fence and not (fence[1][0] == "`" and "`" in fence[2]):
            language = fence[2].strip().split(maxsplit=1)
            opening = (fence[1][0], len(fence[1]), language[0].lower() if language else "")
            continue
        # Four-space/tab indented code is not a top-level proposal table.
        if not line.startswith(("    ", "\t")):
            visible.append(line)
    return visible, contracts



def table_rows(proposal: str, *, strict: bool = True) -> dict[tuple[str, str], str]:
    lines, _ = _markdown_parts(proposal)
    rows = {}
    for line in lines:
        text = line.strip()
        if not (text.startswith('|') and text.endswith('|')):
            continue
        cells = [c.strip().replace(r'\|', '|') for c in re.split(r'(?<!\\)\|', text[1:-1])]
        if len(cells) != 3 or cells[0] == 'Section' or all(re.fullmatch(r':?-+:?', c) for c in cells):
            continue
        if cells[0] not in {'Task Type', 'Science', 'Contributor', 'Research Question',
                            'Reference Baseline', 'Evaluation', 'Workspace', 'Compute Feasibility'}:
            continue
        key = tuple(cells[:2])
        if strict and key in rows:
            raise ValueError(f'duplicate proposal field: {key[0]} / {key[1]}')
        rows[key] = cells[2]
    return rows


def is_benchmark(proposal: str) -> bool:
    return table_rows(proposal, strict=False).get(('Science', 'Track')) == 'benchmark'


def validate_benchmark_proposal(proposal: str) -> dict:
    """Format checks only; scientific adequacy is reviewed by the Proposal agent."""
    rows = table_rows(proposal)
    _, blocks = _markdown_parts(proposal)
    if any(re.search(r"^schema_version:\s*['\"]?rsi-science-contract/", block, re.M) for block in blocks):
        raise ValueError('Benchmark uses one proposal table, not a second Science YAML contract')
    expected = {('Task Type', 'Domain'): 'AI4Sci',
                ('Task Type', 'Involves model training'): 'No',
                ('Science', 'Track'): 'benchmark'}
    if any(rows.get(k) != v for k, v in expected.items()):
        raise ValueError('Benchmark requires AI4Sci / No and Science / Track / benchmark rows')
    required = [('Research Question', 'Scientific question'),
                ('Research Question', "Agent's final deliverable"),
                ('Evaluation', 'Fixed evaluation protocol'),
                ('Evaluation', 'Reward or score definition'),
                ('Evaluation', 'Feedback visible to the agent'),
                ('Evaluation', 'Evaluation information hidden from the agent'),
                ('Workspace', 'Is web search required?'),
                ('Compute Feasibility', 'Compute resources per single experiment run'),
                ('Compute Feasibility', 'Estimated runtime per single experiment run')]
    if any(not rows.get(k) for k in required):
        raise ValueError('Benchmark proposal is missing required task or evaluation fields')
    direction = rows.get(('Evaluation', 'Score direction'))
    if direction not in ('minimize', 'maximize'):
        raise ValueError('Evaluation / Score direction must be minimize or maximize')
    return {'score_direction': direction}
