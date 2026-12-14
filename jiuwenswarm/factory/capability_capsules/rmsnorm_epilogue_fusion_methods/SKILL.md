# Ada sm_89 Norm, Projection and Argmax Fusion

Use `audit_unfused_norms` on the decode capture. Ranks 7 and 8 accounted for 81 RMS_NORM+MUL calls/token at widths 1536 and 3072 (303.7 μs/token). Ranks 3 and 4 cost 531.1 μs/token for the 1536 projection and 100352 LM head. Locate source dispatches with `locate_fusion_hooks`.
