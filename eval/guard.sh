#!/bin/zsh
# usage: guard.sh LIMIT_MB LOG cmd...  — runs cmd at background QoS on 2 threads; kills it if its
# footprint (incl. compressed/swapped pages) passes LIMIT_MB. Samples to LOG.mem every 5 s.
limit=$1 log=$2; shift 2
export OMP_NUM_THREADS=2 ORT_NUM_THREADS=2 MKL_NUM_THREADS=2 TOKENIZERS_PARALLELISM=false
if [[ -n $GUARD_NOT_BACKGROUND ]]; then nice -n 15 "$@"; else taskpolicy -b nice -n 19 "$@"; fi > "$log" 2>&1 &
pid=$!
while kill -0 $pid 2>/dev/null; do
  mb=$(footprint -p $pid 2>/dev/null | awk '/Footprint:/{for(i=1;i<NF;i++) if($i=="Footprint:"){v=$(i+1);u=$(i+2)}; print (u=="GB"?v*1024:(u=="KB"?v/1024:v)); exit}')
  echo "$(date +%T) ${mb:-?}" >> "$log.mem"
  if [[ -n $mb ]] && (( ${mb%.*} > limit )); then echo "KILLED: footprint ${mb} MB > ${limit} MB" >> "$log"; kill $pid; fi
  sleep 5
done
wait $pid
