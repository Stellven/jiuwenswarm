// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LLAMA_LOG_INFO in its own header; this stand-in is for syntax only.
#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t banked_layers, std::size_t hot_experts) {
    if (!gate_set) return;
    if (admitted) {
        LLAMA_LOG_INFO("expert_precision_bank: active banked_layers=%zu hot_experts=%zu\n", banked_layers, hot_experts);
    } else {
        LLAMA_LOG_INFO("expert_precision_bank: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every graph that reads the banks has retired.
void report_stats(bool gate_set, std::size_t layers, std::size_t banked_layers, std::size_t experts, std::size_t hot_experts, std::size_t cold_experts, std::size_t hot_nodes, std::size_t cold_nodes) {
    if (!gate_set) return;
    LLAMA_LOG_INFO("expert_precision_bank: stats layers=%zu banked_layers=%zu experts=%zu hot_experts=%zu cold_experts=%zu hot_nodes=%zu cold_nodes=%zu\n",
        layers, banked_layers, experts, hot_experts, cold_experts, hot_nodes, cold_nodes);
}
