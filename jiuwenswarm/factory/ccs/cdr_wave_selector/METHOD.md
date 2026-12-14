# Method: Post-Cartesian Joint Selection

1. Step A (Prune): Drop combinations blocked by tactics_ledger negative lessons or invalid traits.
2. Step B' (Bounded Cartesian): Compose all admissible (C, D, R) tuples up to cartesian_cap.
3. Step C' (Joint RSI Prediction): Score full (C, D, R) tuples, keep parent_winner anchor, and allocate remaining budget N to top-scoring new candidates.
