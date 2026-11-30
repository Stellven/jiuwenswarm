// Illustration to adapt: read the gate once and keep the unset path free of component work.
#include <cstdio>
#include <cstdlib>
#include <cstring>

// Evaluated once. Never call getenv from a per-operation function.
bool component_enabled() {
    static const char * gate = std::getenv("LLAMA_EXPERT_PRECISION_BANKS");
    static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
    return enabled;
}

int hot_path_entry(int value) {
    if (!component_enabled()) return value;  // stock path: no counter, no lock, no log
    return value;  // component work goes here
}
