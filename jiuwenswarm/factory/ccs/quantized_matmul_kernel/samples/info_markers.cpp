// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines GGML_LOG_INFO in its own header; this stand-in is for syntax only.
#define GGML_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, const char * arch, const char * formats) {
    if (!gate_set) return;
    if (admitted) {
        GGML_LOG_INFO("quantized_matmul_kernel: active arch=%s formats=%s\n", arch, formats);
    } else {
        GGML_LOG_INFO("quantized_matmul_kernel: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t calls, std::size_t vector_path, std::size_t tile_path, std::size_t fallback_path, std::size_t switch_changed) {
    if (!gate_set) return;
    GGML_LOG_INFO("quantized_matmul_kernel: stats calls=%zu vector_path=%zu tile_path=%zu fallback_path=%zu switch_changed=%zu\n",
        calls, vector_path, tile_path, fallback_path, switch_changed);
}
