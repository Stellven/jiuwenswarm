// Regression harness for the November viability candidate and its test-only correction.
// Four activation batches broadcast over two distinct IQ2_XXS weight matrices.
#include "ggml-cpu/repack-iq2-xxs.h"
#include "ggml-cpu/quants.h"
#include <algorithm>
#include <cstdio>
#include <vector>

#ifdef FIXTURE_PLACEMENT
static const ggml_tensor * reserved;
static bool owns_extent(const ggml_tensor * t) noexcept { return t == reserved; }
#endif

int main() {
    auto * ctx = ggml_init({1u << 20, nullptr, false});
    auto * w = ggml_new_tensor_3d(ctx, GGML_TYPE_IQ2_XXS, QK_K, 4, 2);
    auto * x = ggml_new_tensor_3d(ctx, GGML_TYPE_F32, QK_K, 1, 4);
    auto * y = ggml_mul_mat(ctx, w, x);
#ifdef FIXTURE_PLACEMENT
    const iq2_placement placement{ggml_nbytes(w), owns_extent};
    iq2_reserved_placement = &placement;
    if (iq2_repack_traits(w)) return 2; // refused extent must keep plain traits
    reserved = w;
#endif
    auto * traits = const_cast<ggml::cpu::tensor_traits *>(iq2_repack_traits(w));
    if (!traits) return 3;
    w->extra = traits;
    block_iq2_xxs weights[8]{};
    for (int r = 0; r < 8; ++r) weights[r].d = ggml_fp32_to_fp16(float(r + 1));
    iq2_repack_upload(w, weights);
    auto * input = static_cast<float *>(x->data);
    std::fill(input, input + ggml_nelements(x), 1.0f);
    size_t bytes = 0;
    if (!traits->work_size(1, y, bytes)) return 4;
    std::vector<uint8_t> scratch(bytes);
    ggml_compute_params params{0, 1, bytes, scratch.data(), nullptr, false};
    if (!traits->compute_forward(&params, y)) return 5;

    block_q8_K activation{};
    quantize_row_q8_K(input, &activation, QK_K);
    for (int batch = 0; batch < 4; ++batch) {
        for (int row = 0; row < 4; ++row) {
            float expected = 0;
            ggml_vec_dot_iq2_xxs_q8_K(QK_K, &expected, 0, &weights[4 * (batch / 2) + row],
                                      0, &activation, 0, 1);
            float actual = static_cast<float *>(y->data)[4 * batch + row];
            if (actual != expected) {
                std::fprintf(stderr, "batch %d row %d: got %f expected %f\n", batch, row, actual, expected);
                return 1;
            }
        }
    }
    ggml_free(ctx);
    return 0;
}
