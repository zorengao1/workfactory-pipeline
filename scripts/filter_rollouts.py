"""Lightweight validity filter for teacher rollouts (the corpus-wide checks before any quality judging).

A rollout is excluded when it
  - repeats a reasoning span,
  - repeats a tool call,
  - produced no deliverable, or
  - produced deliverables below a minimum amount of content.
These checks catch degenerate or incomplete runs; they say nothing about whether a deliverable is correct.
Thresholds are arguments because the source method names the checks but not their values.

Usage: python scripts/filter_rollouts.py RESULT_DIR [RESULT_DIR ...] --report report.json
RESULT_DIR holds one sub-directory per task with trajectory.traj.json, result.json and workspace/outputs/.
"""
import argparse
import collections
import json
import re
import zipfile
from pathlib import Path

TEXT = {'.md', '.txt', '.csv', '.tsv', '.json', '.html', '.htm', '.xml', '.yaml', '.yml', '.eml', '.py', '.sql', '.jsonl'}


def norm(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def content_chars(path):
    """Characters of real content in a deliverable; None when the format cannot be measured here."""
    suffix = path.suffix.lower()
    try:
        if suffix in TEXT:
            return len(norm(path.read_text(errors='ignore')))
        if suffix in {'.docx', '.xlsx', '.pptx'}:
            with zipfile.ZipFile(path) as z:
                parts = [n for n in z.namelist() if n.endswith('.xml') and n.startswith(('word/document', 'word/header', 'word/footer',
                         'xl/sharedStrings', 'xl/worksheets/', 'ppt/slides/'))]
                raw = ' '.join(z.read(n).decode('utf8', 'ignore') for n in parts)
            # cell values and formulas count as content; markup does not
            return len(norm(re.sub(r'<[^>]+>', ' ', raw)))
    except Exception:
        return 0  # unreadable deliverable
    return None


def repeated_span(text, min_chars, times, share):
    """True when sentence-sized spans occurring `times` or more make up `share` of one reasoning block.

    A phrase that recurs inside a long draft (a table cell, a formula, a standard sentence) is normal work;
    a loop is when the repeats are most of what the block contains.
    """
    spans = [norm(s) for s in re.split(r'(?<=[。！？.!?\n])', text or '')]
    counts = collections.Counter(s for s in spans if len(s) >= min_chars)
    repeated = sum(len(s) * k for s, k in counts.items() if k >= times)
    return repeated >= 200 and repeated >= share * max(1, len(norm(text)))


def check(task_dir, a):
    traj = task_dir / 'trajectory.traj.json'
    if not traj.exists():
        return None
    messages = json.loads(traj.read_text()).get('messages') or []
    reasons, detail = [], {}
    commands, thoughts = [], []
    for m in messages:
        if m.get('role') != 'assistant':
            continue
        thoughts.append(m.get('reasoning_content') or '')
        for call in m.get('tool_calls') or []:
            try:
                commands.append(norm(json.loads(call['function']['arguments']).get('command', '')))
            except Exception:
                commands.append(norm(call['function'].get('arguments', '')))
    # repeated tool calls: the same command back to back, or issued many times overall
    run = best = 1
    for prev, cur in zip(commands, commands[1:]):
        run = run + 1 if cur and cur == prev else 1
        best = max(best, run)
    long_counts = collections.Counter(c for c in commands if len(c) >= a.min_command_chars)
    most = max(long_counts.values(), default=0)
    detail.update(steps=len(thoughts), commands=len(commands), max_consecutive_same_command=best, max_same_command=most)
    if best >= a.consecutive_calls or most >= a.total_calls:
        reasons.append('repeated_tool_calls')
    # repeated reasoning: a looping span inside one block, or the same block across turns
    block_counts = collections.Counter(norm(t) for t in thoughts if len(norm(t)) >= a.min_reasoning_chars)
    same_block = max(block_counts.values(), default=0)
    looping = sum(repeated_span(t, a.min_span_chars, a.span_repeats, a.span_share) for t in thoughts)
    detail.update(max_same_reasoning_block=same_block, reasoning_blocks_with_loop=looping)
    if same_block >= a.block_repeats or looping:
        reasons.append('repeated_reasoning')
    # deliverables
    outputs = task_dir / 'workspace' / 'outputs'
    files = [f for f in outputs.rglob('*') if f.is_file()] if outputs.is_dir() else []
    sizes = {str(f.relative_to(outputs)): content_chars(f) for f in files}
    measured = [v for v in sizes.values() if v is not None]
    detail.update(deliverables=len(files), content_chars=sizes)
    if not files or all(f.stat().st_size == 0 for f in files):
        reasons.append('no_deliverable')
    elif (measured and max(measured) < a.min_content_chars) or (not measured and max(f.stat().st_size for f in files) < a.min_bytes):
        reasons.append('deliverable_below_minimum_content')
    result = json.loads((task_dir / 'result.json').read_text()) if (task_dir / 'result.json').exists() else {}
    return {'task': task_dir.name, 'run_state': result.get('state'), 'keep': not reasons, 'reasons': reasons, **detail}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('result_dirs', nargs='+')
    p.add_argument('--report')
    p.add_argument('--consecutive-calls', type=int, default=3, help='same command this many times in a row')
    p.add_argument('--total-calls', type=int, default=6, help='same command this many times overall')
    p.add_argument('--min-command-chars', type=int, default=40, help='shorter commands are not counted for the overall rule')
    p.add_argument('--block-repeats', type=int, default=3, help='identical reasoning block across this many turns')
    p.add_argument('--min-reasoning-chars', type=int, default=200)
    p.add_argument('--span-repeats', type=int, default=4, help='same sentence this many times inside one reasoning block')
    p.add_argument('--min-span-chars', type=int, default=20, help='a Chinese sentence is often only 20 to 30 characters')
    p.add_argument('--span-share', type=float, default=0.3, help='repeated sentences must make up this share of the block')
    p.add_argument('--min-content-chars', type=int, default=500, help='largest deliverable must hold at least this much text')
    p.add_argument('--min-bytes', type=int, default=2048, help='used only when no deliverable format can be measured as text')
    a = p.parse_args()
    report = {}
    for root in a.result_dirs:
        rows = [r for d in sorted(Path(root).iterdir()) if d.is_dir() and '-interrupted-' not in d.name for r in [check(d, a)] if r]
        rows = [r for r in rows if r['run_state'] == 'complete']
        kept = [r for r in rows if r['keep']]
        reasons = collections.Counter(x for r in rows for x in r['reasons'])
        report[root] = {'complete': len(rows), 'kept': len(kept), 'excluded': len(rows) - len(kept), 'by_reason': dict(reasons), 'rollouts': rows}
        print(json.dumps({'dir': root, 'complete': len(rows), 'kept': len(kept), 'by_reason': dict(reasons)}, ensure_ascii=False))
    if a.report:
        Path(a.report).write_text(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
