"""Report whether the orion process was actually followed, per session, from ~/.claude/state/orion-usage.jsonl.

usage: python -I monitor.py [--project <substring>] [--last N]
Flags per session:
  NO-RISK-SKILL   a software-engineer was launched but orion:risk-levels / orchestrate-stages was never invoked
  NO-REVIEWER     a software-engineer was launched but no architecture-reviewer was launched in the session
  NO-TASK-LINE    a software-engineer launch had no "Task:" line (the split gate should have blocked it)
Skills never invoked in the period are listed at the end: candidates for better descriptions or for removal.
"""
import argparse
import collections
import json
import os

LOG = os.path.join(os.path.expanduser('~'), '.claude', 'state', 'orion-usage.jsonl')
PROCESS = {'orion:risk-levels', 'orion:orchestrate-stages', 'risk-levels', 'orchestrate-stages'}
ALL_SKILLS = ['risk-levels', 'orchestrate-stages', 'correction-round', 'threat-analysis', 'subagent-models',
              'agent-efficiency', 'multi-agent-orchestration', 'software-quality', 'simplicity', 'security',
              'accessibility', 'agent-cost-audit', 'process-monitor']


def bare(name):
    return str(name or '').split(':')[-1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--project', default='')
    ap.add_argument('--last', type=int, default=20)
    a = ap.parse_args()
    if not os.path.exists(LOG):
        print('No usage log yet:', LOG); return 0
    sessions = collections.OrderedDict()
    used = collections.Counter()
    for line in open(LOG, encoding='utf-8'):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if a.project.lower() not in str(r.get('project', '')).lower():
            continue
        sessions.setdefault(r.get('session'), []).append(r)
        if r.get('event') == 'skill':
            used[bare(r.get('name'))] += 1
    for sid, rows in list(sessions.items())[-a.last:]:
        skills = [r['name'] for r in rows if r['event'] == 'skill']
        agents = [r for r in rows if r['event'] == 'agent']
        eng = [r for r in agents if bare(r.get('name')) == 'software-engineer']
        rev = [r for r in agents if bare(r.get('name')) == 'architecture-reviewer']
        flags = []
        if eng and not PROCESS & set(skills):
            flags.append('NO-RISK-SKILL')
        if eng and not rev:
            flags.append('NO-REVIEWER')
        if any(not r.get('task_line') for r in eng):
            flags.append('NO-TASK-LINE')
        print(f"{rows[0]['t']} {str(sid)[:8]} {rows[0].get('project')}")
        print(f"   skills={skills} engineers={len(eng)} reviewers={len(rev)} "
              f"models={sorted(set(str(r.get('model')) for r in agents))} "
              f"flags={flags or 'ok'}")
    print('\nSkill use in period:', dict(used))
    print('Never invoked:', [s for s in ALL_SKILLS if not used[s]])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
