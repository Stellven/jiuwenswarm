// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LLAMA_LOG_INFO in its own header; this stand-in is for syntax only.
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t budget_mib, const char * policy) {
    if (!gate_set) return;
    if (admitted) {
        LLAMA_LOG_INFO("host_expert_store: active budget_mib=%zu policy=%s\n", budget_mib, policy);
    } else {
        LLAMA_LOG_INFO("host_expert_store: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t hits, std::size_t misses, std::size_t evictions, std::size_t advised_bytes, std::size_t peak_bytes) {
    if (!gate_set) return;
    LLAMA_LOG_INFO("host_expert_store: stats hits=%zu misses=%zu evictions=%zu advised_bytes=%zu peak_bytes=%zu\n",
        hits, misses, evictions, advised_bytes, peak_bytes);
}
