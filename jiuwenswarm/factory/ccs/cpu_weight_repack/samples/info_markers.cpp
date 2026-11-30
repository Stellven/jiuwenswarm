// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines GGML_LOG_INFO in its own header; this stand-in is for syntax only.
#define GGML_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, const char * formats, std::size_t interleave, std::size_t cap_mib) {
    if (!gate_set) return;
    if (admitted) {
        GGML_LOG_INFO("cpu_weight_repack: active formats=%s interleave=%zu cap_mib=%zu\n", formats, interleave, cap_mib);
    } else {
        GGML_LOG_INFO("cpu_weight_repack: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t tensors, std::size_t bytes_in, std::size_t bytes_out, std::size_t fallback_tensors, std::size_t selfcheck_fail) {
    if (!gate_set) return;
    GGML_LOG_INFO("cpu_weight_repack: stats tensors=%zu bytes_in=%zu bytes_out=%zu fallback_tensors=%zu selfcheck_fail=%zu\n",
        tensors, bytes_in, bytes_out, fallback_tensors, selfcheck_fail);
}
