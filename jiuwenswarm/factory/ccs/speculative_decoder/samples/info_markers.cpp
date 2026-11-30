// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LOG_INF in its own header; this stand-in is for syntax only.
#define LOG_INF(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t depth_max, std::size_t marginal_cost_pct) {
    if (!gate_set) return;
    if (admitted) {
        LOG_INF("speculative_decoder: active depth_max=%zu marginal_cost_pct=%zu\n", depth_max, marginal_cost_pct);
    } else {
        LOG_INF("speculative_decoder: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t drafts, std::size_t tokens_drafted, std::size_t tokens_accepted, std::size_t depth_changes, std::size_t depth_last, std::size_t depth_max) {
    if (!gate_set) return;
    LOG_INF("speculative_decoder: stats drafts=%zu tokens_drafted=%zu tokens_accepted=%zu depth_changes=%zu depth_last=%zu depth_max=%zu\n",
        drafts, tokens_drafted, tokens_accepted, depth_changes, depth_last, depth_max);
}
