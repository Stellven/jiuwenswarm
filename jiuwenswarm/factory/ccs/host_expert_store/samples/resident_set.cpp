// Illustration to adapt: a budgeted resident set with frequency-then-recency eviction and pinned keys.
#include <cstddef>
#include <cstdint>
#include <list>
#include <map>
#include <utility>

struct expert_key {
    int layer;
    int expert;
    bool operator<(const expert_key & o) const { return layer != o.layer ? layer < o.layer : expert < o.expert; }
};

struct resident_set {
    std::size_t budget_bytes = 0;
    std::size_t expert_bytes = 0;
    std::map<expert_key, std::pair<std::uint64_t, std::uint64_t>> entries;  // count, last_use
    std::map<expert_key, bool> pinned;
    std::uint64_t clock = 0;

    std::size_t bytes() const { return entries.size() * expert_bytes; }

    // Returns false when the demand cannot be admitted (oversize or every victim is pinned).
    bool admit(const expert_key & key) {
        if (expert_bytes > budget_bytes) return false;
        while (bytes() + expert_bytes > budget_bytes) {
            auto victim = entries.end();
            for (auto it = entries.begin(); it != entries.end(); ++it) {
                if (pinned.count(it->first)) continue;
                if (victim == entries.end() || it->second < victim->second) victim = it;
            }
            if (victim == entries.end()) return false;
            entries.erase(victim);
        }
        entries[key] = {1, ++clock};
        return true;
    }
};
