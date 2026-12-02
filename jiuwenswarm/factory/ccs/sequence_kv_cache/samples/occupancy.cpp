// Illustration to adapt: end-of-decode occupancy from the generic memory interface, behind the cached gate.
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <vector>

struct occupancy {
    std::int64_t pos_peak = 0;
    std::size_t  seq_releases = 0;
    std::size_t  slot_failures = 0;
};

// seq_pos_max is the highest position of a sequence, or -1 when it is empty.
void note_decode_end(bool enabled, occupancy & o, const std::vector<std::int64_t> & seq_pos_max) {
    if (!enabled) return;
    for (const std::int64_t p : seq_pos_max) o.pos_peak = std::max(o.pos_peak, p + 1);
}

// Resolve the live owner by memory handle; report only after stock seq_rm succeeds.
void note_seq_rm(bool enabled, bool removed, occupancy & o, std::int64_t p0, std::int64_t p1) {
    if (!enabled) return;
    if (removed && p0 <= 0 && p1 < 0) ++o.seq_releases;   // a whole sequence
}
