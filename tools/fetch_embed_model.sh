#!/bin/bash
# Parallel ranged download of fastembed's multilingual MiniLM ONNX from hf-mirror
set -u
URL="https://hf-mirror.com/Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/resolve/faf4aa4225822f3bc6376869cb1164e8e3feedd0/model_optimized.onnx"
SIZE=235052644
DEST_DIR="$(cd "$(dirname "$0")/.." && pwd)/data/models/multilingual-minilm"
TMP="/tmp/ssa-model-parts"
mkdir -p "$DEST_DIR" "$TMP"

N=16
CHUNK=$(( (SIZE + N - 1) / N ))
PAR=8

fetch_part() {
  local i=$1
  local start=$((i*CHUNK))
  local end=$((start+CHUNK-1))
  [ $end -ge $SIZE ] && end=$((SIZE-1))
  local want=$((end-start+1))
  local out="$TMP/part_$(printf %02d $i)"
  for attempt in 1 2 3 4 5 6; do
    local have=0
    [ -f "$out" ] && have=$(stat -f%z "$out")
    if [ "$have" -ge "$want" ]; then return 0; fi
    local s=$((start+have))
    curl -sL --max-time 600 -r "$s-$end" "$URL" >> "$out" 2>/dev/null
    have=0; [ -f "$out" ] && have=$(stat -f%z "$out")
    if [ "$have" -ge "$want" ]; then return 0; fi
    # truncated payload (rate limit page) -> reset file and retry
    if [ "$have" -gt "$want" ]; then rm -f "$out"; fi
    head -c 200 "$out" 2>/dev/null | grep -q "rate limit" && rm -f "$out"
    sleep $((attempt*3))
  done
  return 1
}

i=0
while [ $i -lt $N ]; do
  pids=""
  for k in $(seq 1 $PAR); do
    if [ $i -lt $N ]; then fetch_part $i & pids="$pids $!"; i=$((i+1)); fi
  done
  for p in $pids; do wait $p || echo "part failed"; done
done

cat "$TMP"/part_* > "$DEST_DIR/model_optimized.onnx"
GOT=$(stat -f%z "$DEST_DIR/model_optimized.onnx")
echo "size=$GOT expected=$SIZE"
if [ "$GOT" -ne "$SIZE" ]; then echo "SIZE MISMATCH"; exit 1; fi
shasum -a 256 "$DEST_DIR/model_optimized.onnx"
echo DONE
