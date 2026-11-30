#!/bin/zsh
# usage: score.sh LABEL [mode=full]  — both sets through the live code, one line each
cd ~/Projects/kb-intelgraph-eval; m=${2:-full}
for w in heldout lab; do
  GUARD_NOT_BACKGROUND=1 KB_VECTOR_DB=${VDB:-combo/vectors.db} KB_MODEL_THREADS=3 ./guard.sh 3072 combo/score-$w-$m.txt ~/Projects/sow2-engagement-repo/.venv/bin/python combo/replay2.py $w $m >/dev/null
  cp combo/v2-result-$w-$m.json combo/score-$1-$w-$m.json
  python3 -c "
import json; r=json.load(open('combo/score-$1-$w-$m.json')); k=lambda x:x.get('kind','deny')
a=[o for o in r if k(o) in('answer','coverage')]; t=[o for o in r if k(o)=='refuse']
print('$1 $w/$m answers',sum(x['ok'] for x in a),'/',len(a),' refuse',sum(x['ok'] for x in t),'/',len(t),' all',sum(x['ok'] for x in r),'/',len(r),' fails',[x['id'] for x in r if not x['ok']])"
done
