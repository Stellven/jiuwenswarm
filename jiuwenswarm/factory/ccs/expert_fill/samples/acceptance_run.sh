#!/bin/sh
# SAMPLE: the runs verify makes, by hand. Tiny pack only; never a full Muse pack. Capped and niced.
#   acceptance_run.sh STOCK_BIN CAND_BIN TINY_PACK [TEXT] [STOCK_CUDA_BIN CAND_CUDA_BIN GPU_PACK]
set -eu
STOCK=$1 CAND=$2 PACK=$3 TEXT=${4:-README.md}
P="The capital of France is"
LONG=$(python3 -c 'print(" ".join(["The capital of France is Paris, and the river that runs through it is the Seine."] * 48))')
run() { systemd-run --user --scope -q -p MemoryMax=16G -p MemorySwapMax=0 nice -n 10 "$@"; }

run "$STOCK/llama-simple" -m "$PACK" -n 32 "$P" > stock.out 2> stock.err
run "$CAND/llama-simple"  -m "$PACK" -n 32 "$P" > off.out   2> off.err
LLAMA_EXPERT_FILL=1 run "$CAND/llama-simple" -m "$PACK" -n 32 "$P" > on.out 2> on.err
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_SKIP_RESIDENT=0 run "$CAND/llama-simple" -m "$PACK" -n 32 "$P" > all.out 2> all.err
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_SKIP_RESIDENT=0 run "$CAND/llama-simple" -m "$PACK" -n 1 "$P" > pre.out 2> pre.err
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_SKIP_RESIDENT=0 LLAMA_EXPERT_FILL_MAX_MIB=1 \
  run "$CAND/llama-simple" -m "$PACK" -n 32 "$P" > bud.out 2> bud.err
cmp stock.out off.out && cmp stock.out on.out && cmp stock.out all.out && cmp stock.out bud.out && echo "parity: byte-identical"
grep -c "expert_fill" off.err || true          # want 0
grep "expert_fill: active" on.err              # want exactly one line
grep "expert_fill: stats" on.err all.err pre.err bud.err
# on: calls>0 selected>0 gpu_cached=0 (CPU build); all: reads>0 bytes_read>0 host_resident_bytes=0;
# pre: calls=0; bud: budget_skipped_bytes>0 and bytes_read below all's

# several ubatches (a prompt of about 900 tokens > the default ubatch of 512) and a longer generation
run "$STOCK/llama-simple" -m "$PACK" -n 96 "$LONG" > long-stock.out 2> /dev/null
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_MAX_TOKENS=0 LLAMA_EXPERT_FILL_SKIP_RESIDENT=0 \
  run "$CAND/llama-simple" -m "$PACK" -n 96 "$LONG" > long.out 2> long.err
cmp long-stock.out long.out && echo "several ubatches: byte-identical"

# values with the fill on every ubatch (prefill included), four ubatches per chunk; -lv 4 shows the info lines
run "$STOCK/llama-perplexity" -m "$PACK" -f "$TEXT" -c 128 -b 128 -ub 32 --chunks 4 2>&1 | grep "Final estimate"
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_MAX_TOKENS=0 LLAMA_EXPERT_FILL_SKIP_RESIDENT=0 \
  run "$CAND/llama-perplexity" -lv 4 -m "$PACK" -f "$TEXT" -c 128 -b 128 -ub 32 --chunks 4 2>&1 | grep -E "Final estimate|expert_fill"

# optional GPU stage: CUDA builds with llama-completion, experts mapped (-lm mmap), a small GPU MoE cache
[ $# -ge 7 ] || exit 0
SCUDA=$5 CCUDA=$6 GPACK=$7
gen() { run "$@" -m "$GPACK" -p "$LONG" -n 64 --temp 0 --seed 1 -no-cnv -lm mmap -ngl 99 --cpu-moe --moe-cache-mib 2 -lv 4 < /dev/null; }
gen "$SCUDA/llama-completion" > g-stock.out 2> g-stock.err
gen "$CCUDA/llama-completion" > g-off.out 2> /dev/null
LLAMA_EXPERT_FILL=1 gen "$CCUDA/llama-completion" > g-on.out 2> g-on.err
LLAMA_EXPERT_FILL=1 LLAMA_EXPERT_FILL_SKIP_CACHED=0 gen "$CCUDA/llama-completion" > g-diag.out 2> g-diag.err
cmp g-stock.out g-off.out && cmp g-stock.out g-on.out && cmp g-stock.out g-diag.out && echo "GPU parity: byte-identical"
grep -h "expert_fill: stats" g-on.err g-diag.err     # gpu_cached > 0 in both; fewer bytes probed in g-on
grep -h "llama_moe_cache: ubatch" g-stock.err       # the cache's hits, about gpu_cached / expert tensors per expert
