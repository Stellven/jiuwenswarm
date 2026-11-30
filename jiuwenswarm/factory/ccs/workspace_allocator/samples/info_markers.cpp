// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LLAMA_LOG_INFO in its own header; this stand-in is for syntax only.
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t budget_mib, std::size_t n_ubatch) {
    if (!gate_set) return;
    if (admitted) {
        LLAMA_LOG_INFO("workspace_allocator: active budget_mib=%zu n_ubatch=%zu\n", budget_mib, n_ubatch);
    } else {
        LLAMA_LOG_INFO("workspace_allocator: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t reserved_bytes, std::size_t peak_bytes, std::size_t n_ubatch_requested, std::size_t n_ubatch_admitted, std::size_t reserves, std::size_t alloc_failures) {
    if (!gate_set) return;
    LLAMA_LOG_INFO("workspace_allocator: stats reserved_bytes=%zu peak_bytes=%zu n_ubatch_requested=%zu n_ubatch_admitted=%zu reserves=%zu alloc_failures=%zu\n",
        reserved_bytes, peak_bytes, n_ubatch_requested, n_ubatch_admitted, reserves, alloc_failures);
}
