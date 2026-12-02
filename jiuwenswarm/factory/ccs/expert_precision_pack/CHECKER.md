# tool.expert_precision_pack capsule checker

**Job:** Produce a GGUF pack whose hot and cold expert banks reproduce the declared map and preserve the source bytes promised by the pack format.

**Rules:**

1. Match the receipt and shard set to the source and plan. When packing was disabled or the budget funded no hot experts, require the `stock_fallback` row to confirm stock-format metadata and byte-for-byte equality of the shards. For a banked plan, check that each original expert has one assignment and that every bank slot and zero-padding slab fits its declared shape.
2. For a banked output, check the `verify` rows against the written tensors. Require preserved nonexpert tensors and cold slabs to equal their stock bytes, hot tensors to have the selected type, and extra expert bytes to fit the supplied budget. When a donor is provided, compare the hot slabs to the donor experts.

**Planted faults:**

- Duplicate one expert's bank slot. Rule 1 rejects the map.
- Substitute another expert's cold slab of the same length. Rule 2 compares the payload.
- Leave bank metadata in a disabled pack. Rule 1 requires a byte-identical stock fallback.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** `pack_format` requires distinct banked layers present in the source expert
tensors, a hot type and at least one zero slot. A repeated layer ID or missing zero-slot declaration fails.
`map_covers_every_expert_once` and `bank_sizes_match_map`
check the map and its padding, `cold_bank_matches_stock` rejects an exchanged cold slab and
`stock_fallback` compares whole shard bytes.

**Checker-agent rules.** Bind the verified pack to the producing plan, stock source, hot donor or
quantizer receipt and admitted byte budget. The checker reads payloads and headers. Any engine
execution claim needs a separate observed load.
