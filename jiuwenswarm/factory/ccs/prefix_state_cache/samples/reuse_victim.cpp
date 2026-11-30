// Illustration to adapt: choose the least recently reused entry, never the entry being saved.
#include <cstddef>
#include <cstdint>
#include <list>

struct cached_state {
    std::uint64_t last_use  = 0;   // set on insertion and on every hit
    std::size_t   size      = 0;
    bool          being_saved = false;
};

std::list<cached_state>::iterator pick_victim(std::list<cached_state> & states) {
    auto victim = states.end();
    for (auto it = states.begin(); it != states.end(); ++it) {
        if (it->being_saved) continue;
        if (victim == states.end() || it->last_use < victim->last_use) victim = it;
    }
    return victim;
}
