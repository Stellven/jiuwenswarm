// Illustration to adapt: read the gate after the early return, never before it.
#include <cstdint>
#include <cstdlib>
#include <cstring>

struct ctx_state {
    bool sched_need_reserve = true;
    std::uint32_t n_ubatch = 2048;
};

void sched_reserve(ctx_state & c) {
    if (!c.sched_need_reserve) {
        return;                      // runs on every decode: nothing component-related above this line
    }
    c.sched_need_reserve = false;
    const char * gate = std::getenv("LLAMA_WORKSPACE_BUDGET");
    const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
    if (enabled) {
        // measure, lower c.n_ubatch if needed, then fall through to the stock reservation
    }
    // stock reservation continues here
}
