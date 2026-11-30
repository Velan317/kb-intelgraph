#!/bin/zsh
# usage: variant.sh LABEL  (env carries the settings) — all three dev sets, graph route, one line each
cd ~/Projects/kb-intelgraph-eval
for spec in "heldout3.json heldout" "heldout.json heldout" "- lab"; do
  set -- ${=spec}; hf=$1; w=$2
  HELDOUT=$( [[ $hf == - ]] && echo heldout.json || echo $hf ) GUARD_NOT_BACKGROUND=1 KB_VECTOR_DB=combo/vectors.db KB_MODEL_THREADS=3 \
    ./guard.sh 3072 combo/var.txt ~/Projects/sow2-engagement-repo/.venv/bin/python combo/replay2.py $w full >/dev/null
  python3 -c "
import json,statistics as st; r=json.load(open('combo/v2-result-$w-full.json')); k=lambda x:x.get('kind','deny')
a=[o for o in r if k(o) in ('answer','coverage')]; t=[o for o in r if k(o) in ('refuse','trap')]
print('$1 ${hf}/$w'.ljust(34), 'answers',sum(o['ok'] for o in a),'/',len(a),' traps',sum(o['ok'] for o in t),'/',len(t),' median_s',round(st.median(o['secs'] for o in r if 'secs' in o),2))"
done
