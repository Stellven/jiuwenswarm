#include <cstdlib>
#include <cstring>

bool llama_expert_preload_enabled() {
    static const int enabled = []() {
        const char * raw = std::getenv("LLAMA_EXPERT_PRELOAD");
        return (raw != nullptr && std::strcmp(raw, "1") == 0) ? 1 : 0;
    }();
    return enabled != 0;
}
