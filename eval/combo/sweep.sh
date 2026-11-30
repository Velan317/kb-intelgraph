#!/bin/zsh
# usage: sweep.sh GP...   — graph-first on both sets per graph-page count, one summary line each
cd ~/Projects/kb-intelgraph-eval
for gp in "$@"; do for w in heldout lab; do
  GP=$gp GUARD_NOT_BACKGROUND=1 KB_VECTOR_DB=combo/vectors.db KB_MODEL_THREADS=3 ./guard.sh 3072 combo/sweep.txt ~/Projects/sow2-engagement-repo/.venv/bin/python combo/replay2.py $w full >/dev/null
  python3 -c "
import json; r=json.load(open('combo/v2-result-$w-full.json')); k=lambda x:x.get('kind','deny')
a=[o for o in r if k(o) in('answer','coverage')]; t=[o for o in r if k(o)=='refuse']
print('GP=$gp $w answers',sum(x['ok'] for x in a),'/',len(a),' refuse',sum(x['ok'] for x in t),'/',len(t),' all',sum(x['ok'] for x in r),'/',len(r),' fails',[x['id'] for x in r if not x['ok']])"
done; done
