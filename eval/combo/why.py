"""Why did the guard remove a correct answer? Raw model answer + each claim's reasons."""
import sys, os
sys.argv = [sys.argv[0], "full"] + sys.argv[1:]
ids = set(sys.argv[2:])
src = open(os.path.join(os.path.dirname(__file__), "e2e.py")).read()
head = src[:src.index("out = []")]
exec(head)
import json
for h in json.loads((S / "heldout.json").read_text())["items"]:
    if h["id"] not in ids: continue
    ctx = asyncio.run(layer.read(agent, "lab@example.com", h["question"]))
    raw = generation.generate_answer(h["question"], [(s.label, s.title, s.text) for s in ctx.sources])
    g = layer.guard(agent, raw, ctx)
    print("==", h["id"], "| fact:", h["facts"]); print("RAW:", raw[:500])
    for c in g.claims: print("  claim:", c.text[:160], "| anchors", c.anchors, "| missing", c.missing_anchors, "| reasons", c.reasons)
