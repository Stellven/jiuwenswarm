// Illustration to adapt: validate indexed ranges without reading tensor bytes.
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>
#include <algorithm>

struct range_entry {
    const char * name;  // borrowed for the loader lifetime
    std::uint16_t shard;
    std::size_t   offset;     // absolute file offset
    std::size_t   nbytes;
    std::size_t   n_expert;   // 0 unless a 3D "_exps" tensor
};

// Hard problem: partial overlap of two different tensors. Identical ranges are aliases (soft).
const range_entry * first_partial_overlap(std::vector<const range_entry *> & sorted) {
    std::sort(sorted.begin(), sorted.end(), [](const range_entry * a, const range_entry * b) {
        return a->shard != b->shard ? a->shard < b->shard : a->offset < b->offset;
    });
    for (std::size_t i = 1; i < sorted.size(); ++i) {
        const range_entry * a = sorted[i - 1];
        const range_entry * b = sorted[i];
        const bool same = a->shard == b->shard && a->offset == b->offset && a->nbytes == b->nbytes;
        if (a->shard == b->shard && b->offset - a->offset < a->nbytes && !same) return b;
    }
    return nullptr;
}
