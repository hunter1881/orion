# usage: python -I audit_agents.py "<path to .../<session-id>/subagents>"
import json, sys, glob, re, collections
cat, n = collections.Counter(), collections.Counter()
per_agent = []
for f in glob.glob(sys.argv[1] + "/agent-*.jsonl"):
    msgs, maxctx = {}, 0
    for line in open(f, encoding="utf-8"):
        try: d = json.loads(line)
        except ValueError: continue
        if d.get("type") != "assistant": continue
        m = d["message"]; u = m.get("usage") or {}
        tok = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("input_tokens", 0)
        e = msgs.setdefault(m.get("id"), {"tok": tok, "k": set()}); maxctx = max(maxctx, tok)
        for x in m.get("content", []) if isinstance(m.get("content"), list) else []:
            if x.get("type") != "tool_use": continue
            i = x.get("input", {}); c = str(i.get("command", "")); p = str(i.get("file_path", ""))
            if re.search(r"\bsleep\b|Start-Sleep|Wait-Process", c) or re.match(r"\s*(tail|Get-Content.*-Tail)", c): k = "wait/poll"
            elif x["name"] == "Read" and re.search(r"\.(png|jpe?g)$", p, re.I): k = "image"
            elif re.search(r"pytest|jest|vitest|dotnet test|mutant|tsc", c): k = "tests"
            elif x["name"] in ("Edit", "Write"): k = "edit"
            elif x["name"] in ("Read", "Grep", "Glob") or re.match(r"\s*(cd [^&]+&&\s*)?(cat|sed -n|head|grep|rg|ls|wc|find)\b", c): k = "read/search"
            else: k = "other cmd"
            e["k"].add(k)
    for e in msgs.values():
        k = "wait/poll" if "wait/poll" in e["k"] else (sorted(e["k"])[0] if e["k"] else "text only")
        cat[k] += e["tok"]; n[k] += 1
    per_agent.append((sum(e["tok"] for e in msgs.values()), len(msgs), maxctx, f.rsplit("agent-", 1)[-1][:12]))
T = sum(cat.values()) or 1
for k, v in cat.most_common(): print(f"{k:12} calls {n[k]:5}  {v/1e6:8.1f}M  {100*v/T:5.1f}%")
print("\ntop agents: total-context calls max-context id")
for r in sorted(per_agent, reverse=True)[:15]: print(f"{r[0]/1e6:8.1f}M {r[1]:5} {r[2]//1000:5}k  {r[3]}")
