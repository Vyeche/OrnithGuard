"""Replay omp session logs through strata-guard's checks (no model, no network).

For each session: convert omp's jsonl to the OpenAI message shape the proxy sees, then call guard_request
before every assistant turn, exactly as the proxy would have. Prints the life bar over time, the strikes,
and the turn where guard or life mode would have stopped the run.
Usage: python3 replay_omp.py SESSION.jsonl [...]
"""
import json
import sys

import strata_guard as g


def to_openai(path):
    msgs = []
    for line in open(path, encoding="utf-8"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = d.get("message")
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
        if role == "user":
            msgs.append({"role": "user", "content": g.text_of([p for p in parts if isinstance(p, dict)])})
        elif role == "assistant":
            calls = [p for p in parts if isinstance(p, dict) and p.get("type") == "toolCall"]
            text = g.text_of([p for p in parts if isinstance(p, dict) and p.get("type") == "text"])
            msg = {"role": "assistant", "content": text}
            if calls:
                msg["tool_calls"] = [{"id": c.get("id"), "type": "function",
                                      "function": {"name": c.get("name"), "arguments": json.dumps(c.get("arguments") or {})}}
                                     for c in calls]
            msgs.append(msg)
        elif role == "toolResult":
            msgs.append({"role": "tool", "tool_call_id": m.get("toolCallId"),
                         "content": g.text_of([p for p in parts if isinstance(p, dict)])})
    return msgs


def replay(path, ctx=262144):
    msgs = to_openai(path)
    turns = [i for i, m in enumerate(msgs) if m["role"] == "assistant" and i > 0]
    first_stop, notes = {}, {}
    for mode in ("guard", "life"):
        if hasattr(g, "reset_notes"):
            g.reset_notes()                      # one proxy process per run
        notes[mode] = 0
        for i in turns:
            d = g.guard_request({"messages": msgs[:i]}, mode, ctx)
            notes[mode] += len(d.log.get("notes") or [])
            if d.stop_text and mode not in first_stop:
                first_stop[mode] = (i, d.log.get("action"), d.log.get("life"))
    lives = [g.assess(msgs[:i]).life for i in turns]
    st = g.assess(msgs)
    return {"turns": len(lives), "life_end": st.life, "life_min": min(lives) if lives else 100,
            "life_path": lives[::max(1, len(lives) // 12)], "stages": st.stages, "stops": first_stop,
            "max_strike": st.strike, "notes": notes}

if __name__ == "__main__":
    for p in sys.argv[1:]:
        print(p.split("/sessions/")[-1][:110])
        print("   ", json.dumps(replay(p)))
