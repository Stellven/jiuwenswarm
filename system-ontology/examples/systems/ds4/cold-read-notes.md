# Cold-read notes: describing ds4 from schema-reference.md, dictionary.md and engines/ds4.md only

Written before the checker was run. One line per moment of doubt. Categories: (i) unclear term, (ii) ambiguous field, (iii) fact with no place, (iv) required field not fillable, (v) YAML form.

## (i) Unclear or conflicting terms

- `selects`: the dictionary says the sub-field naming the chosen operation is `target`; the field reference lists `selects.operation`. I followed the field reference.
- `allocation`: the dictionary lists the values as pinned, reclaimable_mapping, transient, direct_read, elastic; the field reference lists read_through instead of direct_read. The dictionary entry for `direct_read` then says it is not an allocation kind. `backed_by` in the dictionary also says "a mapping or a direct read".
- `engine`: the dictionary says "nine aspects from boundary to artifact", but the aspect is called `delivery` everywhere else (and the vocabulary table says artifact was renamed).
- `status`: there is no value for "I read it in the source code" or for "the note author computed it from two reported numbers". `reported` is defined as paper, documentation or source comments. I used `reported` for everything read from ds4 code and for the computed expert count (40 x 384).
- `basis`: `code` means "the implementation was read", but by whom? I read no code; the author of ds4.md did. I carried over ds4.md's two marks, "read in the code" and "read in the documents", as code/docs. Where ds4.md cites "a comment at line N" inside a .c file I used `header_comment`, although that term is defined as the file's header comment, which a mid-file comment is not.
- `per_step` vs per layer: ds4's expert dispatch, cache lookup and route read-back happen once per layer per token. `timing` has no per-layer value; I used per_step.
- `per_window`: defined as "each verify window". ds4 calls it a round; I assumed they are the same thing. It is unclear what a non-speculating engine's decode step is: a window of one, or a step.
- `runs` for a subsystem: unclear whether a grouping component should list the union of its parts' timings or something else. I listed the union.
- `host_loop`: "owns the order of work across layers and the state that outlives a layer". In ds4 the state that outlives a layer is kept by another component (kv-state), so the decode loop fits only the first half of the definition.
- `data_source` vs `weight_loader` vs `file_reader`: mapping the model file and registering the same pages with the GPU is all three at once (exposes the file, makes the in-memory form, gives stable access). I chose weight_loader.
- `memory_governor`: the Engram prewarm (background read into the page cache, stops under memory pressure) is the nearest thing to "adjusts memory use while the engine runs", but it only gives a hint to the OS. Could equally be policy_runner or data_mover.
- `policy_runner`: defined as running a policy "that changes binding over time". The DSpark scheduler changes an amount of work, not binding; it has its own role (speculation_controller), so I used that, but then the definition of `policy_runner` and the definition of `policy` ("binding or work amount") do not line up.
- `fast_memory` / `slow_memory` on a unified-memory machine: there is one pool. I used fast_memory for everything in RAM and storage for SSD. slow_memory is never used.
- `model_file` as a flow sender: not in the dictionary at all; only mentioned inside the meaning of `flows[].sender`. Unclear whether a second file (the DSpark support file, the KV checkpoint files) is also `model_file`.
- `mechanisms[]` (system and component): "list of text" naming families. Nothing says whether these must be ids of existing mechanism files (mech/...) or free family names, nor what the existing family names are. Only two names appear in the two documents: partial-residency-of-selected-weights and draft-then-verify. I used those and invented names for the others on components.
- `policies[]` on a component: names of policies "it runs", but policies are defined in an engine spec and there is no spec for this target. I invented names (expert_cache_eviction, dspark_pause, kv_checkpoint_retention, engram_prewarm).
- `implements_stages[]`: stages are defined in an engine spec; there is none. I used the dictionary's example names load, prefill, decode, draft, verify, commit.
- `state.owns/reads/writes`: state names come from "the model description or the engine spec". Engine bookkeeping states (expert_heat, expert_cache_index, kv_row_counters, speculation_snapshots, ...) have nowhere to be declared without a spec, so those names are unanchored.
- `decisions` is glossed "tunable item" but many ds4 "decisions" are fixed design rules (victim order, counts-not-time). I put them there anyway.
- `claims` vs `costs` on a component: "SSD streaming is slower than resident mode" is both a stated result and a cost.

## (ii) Ambiguous fields

- `flows[].sender` / `receiver`: full component id (comp/ds4/x) or short name? I used the full id.
- `flows`: unclear whether flows may name components that are parts of a subsystem, or only the top-level components listed in `components[]`. I used the leaf parts.
- `flows[].carries.content` for the router result read back to the CPU: activations (forward-pass result), signal (a policy reads it), or control? I used activations to the dispatcher and signal to the eviction policy.
- `flows[].carries.content` for a size passed at startup (non-expert weight size to the memory planner): signal or plan? Used signal.
- `flows[].carries.ref`: one ref per flow, but the session state restored from a checkpoint is five model states. I wrote one (compressed_kv).
- `flows` for the offline preparer: its output is the model file. `model_file` is allowed only as a sender, so I sent the flow to `external`.
- `flows` for the distributed coordinator: the peer machine is neither a component nor clearly `external` (request/response are what cross the outer boundary). I only drew flows between the kernels and the coordinator.
- `resource_expectations[].held_on`: "the kind of memory or processor". Unclear whether this wants the resource enum (fast_memory, storage), a memory pool kind (unified_ram, nvme) or a pool id (mem0). I used the resource enum words.
- `resource_expectations[].amount: UNSET` — bare UNSET as a value; unclear if allowed for a `value` type or whether the field should be left out.
- `value.unit_basis: UNSET` is allowed on a value but not on a statement (statement lists only decimal, binary). The KV checkpoint budget "4096 MB" has an unknown basis; I wrote UNSET on the value.
- `value.unit`: with unit_basis binary, should the unit be written GB or GiB? I wrote GiB plus unit_basis binary.
- `decisions[].value` with variants per platform (cache percent 80, 86 on Apple; scheduler window 4, 16 on two Sparks): one value only. I put the DGX Spark relevant default as the value and the variants in `source` or `note` text, which is the wrong place for them.
- `decisions[].resolved_at` for a command-line switch (--mtp-exact-sampling, cross-quantization reuse): design, startup or runtime? It is fixed by the user at launch. I used startup. For a per-request parameter (temperature decides the accept rule) I used runtime, though no policy changes it.
- Where does a model property go when the engine relies on it: the 128-row raw window and the compression rule are model structure, but I also listed them as `decisions` of kv-state because there is no other place on a component for "what it must implement".
- `data[].size` vs quantization: sizes of weights depend on the quantization (Q2 152 GiB, Q4 294, MXFP4 278), which is an engine/offline choice, not a property of the model. I left size off the weights and wrote three statements with `conditions.quantization`. `encoded_bits` similarly: ds4.md gives format names (IQ2_XXS, Q2_K, Q8), not bits per parameter, so I left it out.
- Is the DSpark draft module part of the `model`? It is a separate support file matched to the checkpoint. I put its operation and weights into the model file because `draft` is an operation kind.
- `performs[]` for gpu-kernels: it computes every operation. Listing all of them makes `performs` uninformative; nothing says whether the table reader "performs" engram_lookup (it reads rows; the kernels consume them). I gave engram_lookup to the reader.
- `equivalence` on draft-verify-commit: one level only, but ds4 has three (numeric at temperature 0, approximate in default sampling, distribution_exact with exact sampling). I wrote numeric with the other two in `holds_when` text.
- `equivalence` on prefix-reuse: bit_exact in the same quantization, approximate across quantizations. Same problem.
- `verification[].method` for "same logits under a different cache policy": parity_with_reference (reference = the same engine otherwise configured) or invariant_test? Used parity_with_reference.
- `claims[].conditions`: free object; I used model, hardware, workload keys. For claims measured on other models (GLM 5.3, V4 Flash) it is unclear whether they belong in a description whose only target is V4.1 on DGX Spark.
- `sources[].ref` when the code read was the Metal path but the target is CUDA on DGX Spark: nowhere to say "read on another backend" except `not_read`.
- `product.form`: free text; the examples in the reference are "written from scratch, patches on an upstream". ds4.md does not say "from scratch" in so many words.
- `statements[].subject`: free text. I used the model id for whole-model facts and operation or data ids for the rest; nothing says what forms are accepted.

## (iii) Facts with no place

- The offline hot-expert list as the starting point of the eviction policy: `prior` exists only inside a spec policy. On the component I could only write a decision.
- "Target, not guarantee" for a user-given cache size, and admission refusal when it does not fit.
- Heat decay clock unit (every 16 generated tokens, prefill does not advance it): only as decision text.
- Selection of data rows known before any computation (Engram rows from the token-history hash): `selection` must select an operation, so engram_lookup is a plain compute and the "known in advance" property is lost. Same for the indexer that picks at most 512 compressed rows.
- Overlap of reading with computing (route result -> read while shared expert computes; row read while layer 0 computes; next-layer read during prefill): `overlaps` exists only in a spec's execution aspect. In the component layer it is only decision text.
- The dependency "bit-exactness holds because of invariant sum_order_independent_of_split": equivalence has no link to an invariant.
- The data model has no `note` on `data[]`: gate/up/down blocks of an expert, the E4M3 row encoding, and "row-addressable table" could only go into statements.
- Mutual exclusion and coexistence of mechanisms per model (V4 Flash DSpark cannot be used with SSD streaming, V4.1 can): `conflicts_with` is on mechanism files only.
- The engine supports six model families, each with its own shape table; a system has `targets` but no "supported models" list. Mentioned in summary and coverage only.
- Bounded rollback (at most 5 saved prefixes) and the third outcome "invalidate the whole session and re-prefill from the token list": decisions text on two components.
- Draft module's window must be refilled by 128 ordinary steps after a session restore.
- Session batching, `--power N`, Blackwell FP4 path, pipeline parallelism: mentioned in ds4.md section 12 only; no component written, so they appear nowhere except coverage.
- The slide-vs-source corrections in ds4.md section 2 (for example "CPU computes cold experts" is false): the only place is `not_responsible_for` on the cache.
- Multi-GPU layouts (whole layers per card, paired cards each holding half the experts).
- Tensor formats accepted by the engine: put as a decision value on gpu-kernels, a long comma list.
- The disagreement between the ds4 shape table (40 layers) and the Strata notes (41 x 384 = 15,744 experts): written as two statements on the same property; I do not know whether that is how a disagreement should be recorded when one side is a computed number.
- A tokenizer and a sampler surely exist but ds4.md says nothing usable (only "CPU: sampling"), so there is no tokenizer or sampler component, and sampling facts sit in draft-verify-commit and decode-loop.

## (iv) Required fields that could not be filled

- `runs[]` on the offline model preparer (comp/ds4/model-preparation): no timing value means "before the engine exists". I wrote an empty list.
- `drafts` on the draft operation: the reference says it is an object stating "how many outputs it proposes at most and of what" but lists no sub-fields. I guessed `max` and `of`.
- `operations[].reads` for kv_compress and attention: which weights the compressor and indexer use is not in ds4.md; I listed none for kv_compress.
- `sources[]` for api-server: only documentation about prefix reuse and batching mentions the server; the component is nearly empty.
- `responsibility` for gpu-kernels and api-server is filled from very little; the kernels were not read at all.
- `data[]` for token embedding / layer 0 encoding: ds4.md mentions "GPU encodes layer 0" but no embedding operation or weights, so the model has no embedding operation.
- Sizes: no split of the 152 GiB between expert and non-expert weights, so `expert_weights.size` and `dense_weights.size` are absent, which probably makes any "does it fit" predicate return unknown.
- `resource_expectations[].held_on` for the DSpark file: not stated where it is kept; wrote UNSET.

## (v) YAML form

- Multi-document file for components: is `---` wanted before the first document too? I started without it.
- Quoting: I double-quoted every free text. Unsure whether ids containing `/` (comp/ds4/x) need quotes; left them bare.
- A value that is itself a comma list (accepted tensor formats): one quoted string or a YAML list? `decisions[].value` is a `value`, and "list value" is a different type, so I used one string.
- `runs: []` for an empty list.
- `value: true` and `value: counts` as bare values of a decision.
- `conditions:` nested mapping with free keys.
- Value object inside a decision: `value:` containing `value:` looks odd but is what the reference describes.
- `used_in_layers` statement value: "1 and 14" as a string, or a YAML list [1, 14]? Used a string.

## After the checker

First pass: `validate` reported all 23 ds4 documents as passing (0 structural errors). `system sys/ds4` reported 11 blocking issues, all of one kind, and 21 non-blocking ones. After the fixes below: 0 blocking, 20 non-blocking.

### Blocking errors I had made

- `mechanisms[]` on the system and on 9 components (11 entries, 6 distinct names): "mechanism ... does not exist". I had written family names (partial-residency-of-selected-weights, draft-then-verify, and four I invented). The accepted form turned out to be the id of an existing mechanism file (mech/hot-expert-residency, mech/draft-then-verify, mech/low-bit-expert-quantization); I learned those ids only from the `validate` listing. The two documents could not have told me this, and they were misleading: the field is typed "list of text", its meaning says "mechanism families", the dictionary defines `family` as "the short name" and gives "Partial residency of selected weights" as its example, and neither document says the entries must resolve to existing files, lists the existing mechanisms, or shows an id of the form mech/.... The only hint is one phrase in the vocabulary table ("ids mech/..."). Even the name the dictionary itself uses in an example (draft-then-verify, under `needs`) was rejected without the mech/ prefix.
- Consequence of that rule which the documents are silent on: three ds4 mechanisms have no existing mechanism file (whole-model mapping shared with the GPU, table on disk read by row, hiding read latency behind computation), so the only way to pass was to delete them from `mechanisms`. The description is now less complete than the first pass. I also did not map ds4's resident/missing split to mech/work-based-prefill-split because I cannot tell from its name alone whether it is the same thing.

### Errors the checker did not catch

- Duplicate key: I wrote `system: sys/ds4` twice in comp/ds4/expert-split-dispatch. `validate` passed it. Fixed by hand. The reference does not say duplicates are rejected, and they are not.
- `runs: []` on the model preparer passed although `runs` is required. So "required" means the key is present, not that the list is non-empty; the reference does not say which.
- `drafts: {max: 5, of: tokens}` passed although I guessed both sub-field names. Either any sub-field is accepted under `drafts` or I guessed right; the reference gives no way to know.
- Two `reported` statements with different values for routed_expert_count (15360 and 15744) produced no value_conflict, although the dictionary says the checker reports disagreeing statements of the same standing. Perhaps that check runs only when a spec is solved; the documents do not say when.
- Unanchored names passed silently: invented policy names in `policies[]`, invented engine state names in `state.owns`, stage names in `implements_stages`, `held_on: UNSET`, flows naming sub-components. So I still do not know whether these forms are right, only that they are not checked here.

### Non-blocking findings

- "the flow carries weights, but no ref says which one" on flows.prepared_model_file: the reference marks `carries.ref` as optional and does not say it is expected when content is weights. Fixed by adding a ref, but one ref cannot say "the whole file" (I wrote expert_weights, which is incomplete).
- "how to verify it alone is not written" on 17 components: `verification[]` is optional in the reference, and nothing says its absence is reported. I left these, because ds4.md names a check for only two components (cache parity across capacities, logits parity across cache policies) and I was told not to invent. A documented way to say "the source names no check" would be needed; end_to_end_only asserts something different (that it cannot be checked alone).
- "it owns no state, runs no policy, performs no model operation, implements no stage and is not on the engine's outer boundary; by the decomposition rule it is not enough to be a component on its own" on memory-plan, expert-split-dispatch and distributed-tp: this is the decomposition rule the task referred to. It is not in either document. The reference says only "one part with a single responsibility". Had the rule been written there (a component must own state, run a policy, perform an operation, implement a stage, or sit on the outer boundary) I would have merged memory-plan into the cache, given expert-split-dispatch the expert_ffn operation or a stage, and given distributed-tp a state or folded it into the kernels. The rule also interacts with two roles: a memory_planner and an assigner by their dictionary definitions naturally have none of the five things, so the fixed role set and the rule pull in different directions. Left unfixed (non-blocking) so the first decomposition stays visible.
- The checker reported the basis summary per component as the deepest basis listed. For prefix-reuse it says "the implementation was read" although only default values and a header were read; `basis` is per source but the summary is per component, which the documents do not explain.
