// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LLAMA_LOG_INFO in its own header; this stand-in is for syntax only.
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t tensors, std::size_t shards) {
    if (!gate_set) return;
    if (admitted) {
        LLAMA_LOG_INFO("checkpoint_reader: active tensors=%zu shards=%zu\n", tensors, shards);
    } else {
        LLAMA_LOG_INFO("checkpoint_reader: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t tensors, std::size_t shards, std::size_t bytes_indexed, std::size_t expert_tensors, std::size_t rejected) {
    if (!gate_set) return;
    LLAMA_LOG_INFO("checkpoint_reader: stats tensors=%zu shards=%zu bytes_indexed=%zu expert_tensors=%zu rejected=%zu\n",
        tensors, shards, bytes_indexed, expert_tensors, rejected);
}
