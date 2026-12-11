# Hybrid recurrent rollback integration

Follow [METHOD.md](METHOD.md). Locate the proposer, verifier, memory update, sampler and sequence trim hooks on the target before editing. Write down the verified input positions and the accepted prefix for each rejection point. Inspect both recurrent histories and the attention KV boundary after rollback. Compare continuation against ordinary greedy decoding and retain the proposed and accepted draft counts.
