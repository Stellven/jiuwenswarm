// SAMPLE (starting point, not the change): where the selected experts are known and their host bytes are not
// yet used - two routes at stock 9048bad8, chosen per layer when the graph is built.
//
// Route A, layers without a MoE cache lookup (CPU-only, --cpu-moe without --moe-cache-mib, large ubatches): the
// eval callback on the router output. build_moe_ffn names it `ffn_moe_topk-<il>` (an I32 view [n_expert_used,
// n_tokens] of the argsort). ggml_backend_sched_compute_splits, when an eval callback is set, asks the callback
// about every node (ask=true), computes the nodes up to the first one it wants, synchronizes and then calls it
// again (ask=false) AFTER that node is computed. So:
//   - asking for ffn_moe_topk-<il> -> the callback runs after routing and BEFORE the expert MUL_MAT_IDs (good);
//   - asking for ffn_moe_{up,gate,down}-<il> or a MUL_MAT_ID node -> it runs AFTER the matmul read the pages
//     (fill too late; verify: fill_before_matmul).
// Match the exact name: the MoE cache lookup derives `ffn_moe_topk-<il> (cont)` and `... (reshaped)` nodes.
// The callback slot is shared with users (llama-eval-callback, imatrix): chain, never replace.
//
// Route B, layers the MoE cache looks up (--moe-cache-mib, ubatches up to 32 tokens): the copy callback of the
// layer's slot map. Asking for a node cuts the graph there, and the CUDA backend fuses ops only inside one piece:
// a cut at ffn_moe_topk-<il> in a cached layer changed the greedy text on the tiny pack (identical again with
// GGML_CUDA_DISABLE_FUSION=1). The slot map copy needs no cut: the scheduler calls the copy callback at the start
// of the lookup's split, and llama_moe_cache::copy plans and uploads the misses right after it.

// in the context constructor, after cparams.cb_eval is copied from the params:
//     if (gate_on && !model.no_alloc()) {                           // no fill in memory-fit probes
//         saved_cb = cparams.cb_eval; saved_ud = cparams.cb_eval_user_data;
//         cparams.cb_eval = fill_eval; cparams.cb_eval_user_data = this;
//         LLAMA_LOG_INFO("expert_fill: active threads=%d ...\n", ...);   // the one activation marker
//     }

// in process_ubatch, when a new graph is built and BEFORE ggml_backend_sched_alloc_graph (which rewires node
// sources to split input copies): mark the layers with a GET_ROWS of a `moe_cache.slot_map-<il>` (route B).
static void scan_cached_layers(ggml_cgraph * gf, std::vector<bool> & at_upload, size_t n_layer) {
    at_upload.assign(n_layer, false);
    for (int i = 0; i < ggml_graph_n_nodes(gf); ++i) {
        const ggml_tensor * node = ggml_graph_node(gf, i);
        if (node->op != GGML_OP_GET_ROWS || !node->src[0] ||
                std::strncmp(ggml_get_name(node->src[0]), "moe_cache.slot_map", 18) != 0) {
            continue;
        }
        const char * dash = std::strrchr(ggml_get_name(node->src[0]), '-');   // slot_map-<il>, slot_map_cpu-<il>
        const int il = dash ? std::atoi(dash + 1) : -1;
        if (il >= 0 && il < (int) n_layer) at_upload[il] = true;
    }
}

// route A
static bool fill_eval(ggml_tensor * t, bool ask, void * ud) {
    auto * ctx = static_cast<my_context *>(ud);
    const int il = ctx->fill_this_ubatch ? layer_of_exact(ggml_get_name(t), "ffn_moe_topk-") : -1;
    const bool ours = il >= 0 && !ctx->at_upload[il];
    if (ask) {
        return ours || (ctx->saved_cb && ctx->saved_cb(t, true, ctx->saved_ud));
    }
    if (ours) {
        ctx->fill_layer(il, t);                   // strided ids via ggml_backend_tensor_get; blocks until read
    }
    // Forward to the user's callback only for nodes it asked for. The scheduler asked once (ask=true) for the
    // union of both callbacks; re-asking here tells which one wanted this node. A callback without side effects
    // on ask=true can be re-asked safely; keep the answer from the ask pass instead if yours has them.
    if (ctx->saved_cb && ctx->saved_cb(t, true, ctx->saved_ud)) {
        return ctx->saved_cb(t, false, ctx->saved_ud);
    }
    return true;                                  // false would stop the graph
}

// route B: in the context's copy callback (sched_copy_experts), before `moe_cache->copy(backend, src, dst, graph)`
static void fill_at_upload(my_context * ctx, ggml_backend_t backend, const ggml_tensor * slot_map,
        const ggml_tensor * dst, ggml_cgraph * graph) {
    // il from the slot map name; only layers marked by scan_cached_layers
    // the lookup GET_ROWS of this split has src[0] == dst; its src[1] holds the selected ids (contiguous I32),
    // computed in an earlier split: read them as the cache does
    //     ggml_backend_tensor_get_async(backend, sel, ids.data(), 0, ggml_nbytes(sel));
    //     ggml_backend_synchronize(backend);
    // then ctx->fill_ids(il, ids): the cache has not planned yet, so is_cached() is this ubatch's hit set
}

// ids -> ranges, shared by both routes. Per selected id e and expert tensor w of the layer (ffn_up_exps,
// ffn_gate_exps, ffn_down_exps, ffn_gate_up_exps when present):
//     selected++;
//     if (moe_cache && moe_cache->is_cached(il, e)) { gpu_cached++; if (skip_cached) continue; }
//     if (w->buffer is not host)                     { unmapped++; continue; }
//     range = [w->data + e*w->nb[2], w->nb[2])       // the read pool resolves it to (file, offset) or unmapped
// is_cached reads the host slot map: a slot below n_slots is a hit served from the device bank (its host bytes are
// not read); any other expert is uploaded from or computed on the host bytes, so only those need the fill.
//
// decode only by default: set fill_this_ubatch = (ubatch.n_tokens <= max_tokens) in process_ubatch before the
// graph is computed, and reset the byte budget there (graph reuse keeps the callbacks installed on the scheduler).
//
// GPU arms (-ngl 99 --cpu-moe): run with -lm mmap - the default load mode can copy the host experts to a pinned
// CUDA_Host buffer, which is not a file mapping (every range then counts as unmapped).
