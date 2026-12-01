// Illustration to adapt: lower the per-slot draft request with the cached gate; never raise it.
#include <algorithm>
#include <cstdlib>
#include <cstring>

struct draft_request { int n_max = -1; };

int controller_depth(int slot);   // no-throw query; configuration must have succeeded

void build_draft_request(draft_request & req, int slot, int n_draft_max, int mode_max, bool round_observable) {
    static const char * gate = std::getenv("LLAMA_SPEC_DEPTH_CONTROL");
    static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
    req.n_max = n_draft_max;                    // stock value
    if (!enabled || !round_observable || n_draft_max <= 1 || mode_max <= 1) return;
    req.n_max = std::min({n_draft_max, mode_max, controller_depth(slot)});
}
