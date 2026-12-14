// Optional engine-side marker for the Tier-3 counter contract. Requires NVTX3 headers.
// Place one scope around the entire synchronized, single-token decode operation.
#pragma once

#include <cstdlib>
#include <cstring>
#include <nvtx3/nvToolsExt.h>

namespace factory_lab {
class DecodeStep final {
public:
    explicit DecodeStep(bool single_token_generation) : active_(single_token_generation && enabled()) {
        if (active_) nvtxRangePushA("factory_decode_step");
    }

    ~DecodeStep() {
        if (active_) nvtxRangePop();
    }

    DecodeStep(const DecodeStep&) = delete;
    DecodeStep& operator=(const DecodeStep&) = delete;

private:
    static bool enabled() {
        static const bool enabled = [] {
            const char* flag = std::getenv("FACTORY_PROFILE_DECODE_MARKERS");
            return flag && std::strcmp(flag, "1") == 0;
        }();
        return enabled;
    }
    bool active_;
};
}  // namespace factory_lab
