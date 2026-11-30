// Illustration to adapt: two matmul-by-id launches per projection and an exact combine.
// The graph calls are stand-ins with the stock ggml signatures, declared here for syntax only.
struct ggml_context; struct ggml_tensor;
ggml_tensor * ggml_mul_mat_id(ggml_context *, ggml_tensor * as, ggml_tensor * b, ggml_tensor * ids);
ggml_tensor * ggml_add(ggml_context *, ggml_tensor * a, ggml_tensor * b);

struct layer_banks { ggml_tensor * hot_w; ggml_tensor * cold_w; ggml_tensor * hot_ids; ggml_tensor * cold_ids; };

// Each bank reads zero for the slots of the other bank, so the sum equals what one stacked tensor would give.
// A layer with no hot (or no cold) experts has one bank only and skips the add.
ggml_tensor * banked_mul_mat_id(ggml_context * ctx, const layer_banks & b, ggml_tensor * cur) {
    ggml_tensor * hot  = b.hot_w  ? ggml_mul_mat_id(ctx, b.hot_w,  cur, b.hot_ids)  : nullptr;
    ggml_tensor * cold = b.cold_w ? ggml_mul_mat_id(ctx, b.cold_w, cur, b.cold_ids) : nullptr;
    return hot && cold ? ggml_add(ctx, cold, hot) : (hot ? hot : cold);
}
