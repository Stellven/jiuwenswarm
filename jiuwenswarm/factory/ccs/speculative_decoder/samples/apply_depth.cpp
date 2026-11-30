// Illustration to adapt: lower the per-slot draft request with the cached gate; never raise it.
#include <algorithm>
#include <cstdlib>
#include <cstring>

struct draft_request { int n_max = -1; };

int controller_depth(int slot);   // supplied by the controller unit

void build_draft_request(draft_request & req, int slot, int n_draft_max) {
    static const char * gate = std::getenv("LLAMA_SPEC_DEPTH_CONTROL");
    static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
    req.n_max = n_draft_max;                    // stock value
    if (!enabled) return;                       // nothing else runs on the unset path
    req.n_max = std::min(n_draft_max, controller_depth(slot));
}
