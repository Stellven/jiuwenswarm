// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LLAMA_LOG_INFO in its own header; this stand-in is for syntax only.
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t budget_mib, std::size_t n_ctx) {
    if (!gate_set) return;
    if (admitted) {
        LLAMA_LOG_INFO("sequence_kv_cache: active budget_mib=%zu n_ctx=%zu\n", budget_mib, n_ctx);
    } else {
        LLAMA_LOG_INFO("sequence_kv_cache: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t kv_bytes, std::size_t n_ctx_requested, std::size_t n_ctx_admitted, std::size_t pos_peak, std::size_t seq_releases, std::size_t slot_failures) {
    if (!gate_set) return;
    LLAMA_LOG_INFO("sequence_kv_cache: stats kv_bytes=%zu n_ctx_requested=%zu n_ctx_admitted=%zu pos_peak=%zu seq_releases=%zu slot_failures=%zu\n",
        kv_bytes, n_ctx_requested, n_ctx_admitted, pos_peak, seq_releases, slot_failures);
}
