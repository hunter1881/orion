"""Print the numbers of one subagent for its rounds-log row: tool uses, tokens, minutes.

usage: python -I round_usage.py "<.../<session-id>/subagents>" <agent id>

- tool_uses: tool_use blocks in the agent's assistant messages, without the final SubagentHandback
  (the hand-back notice does not count it either).
- tokens: total context of the agent's last model call (input + cache read + cache creation + output),
  the measure the hand-back notice reports as subagent_tokens (checked 2026-11-20 on two agents:
  equal on one, 42 tokens lower out of 61 448 on the other). Prefer the notice when you have it.
- minutes: from the first to the last timestamp of the transcript (includes time asleep on background runs).
Standard library only; reads the transcript, writes nothing.
"""
import datetime
import json
import sys
from pathlib import Path


def usage(transcript: Path) -> dict:
    tool_ids, last, stamps = set(), None, []
    for line in transcript.open(encoding="utf-8"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("timestamp"):
            stamps.append(datetime.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")))
        if d.get("type") != "assistant":
            continue
        m = d.get("message") or {}
        u = m.get("usage")
        if u:
            last = u
        for x in m.get("content") if isinstance(m.get("content"), list) else []:
            if x.get("type") == "tool_use" and x.get("name") != "SubagentHandback":
                tool_ids.add(x.get("id"))
    tokens = None
    if last:
        tokens = sum(last.get(k, 0) or 0 for k in
                     ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
    minutes = round((max(stamps) - min(stamps)).total_seconds() / 60, 1) if stamps else None
    return {"tool_uses": len(tool_ids), "tokens": tokens, "minutes": minutes}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    agent = sys.argv[2].removeprefix("agent-")
    path = Path(sys.argv[1]) / f"agent-{agent}.jsonl"
    if not path.is_file():
        sys.exit(f"no transcript at {path}")
    print(json.dumps(usage(path)))
