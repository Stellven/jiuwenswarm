// Illustration to adapt: page-aligned advice over a range of a mapping, clamped to the mapping.
#include <cstddef>
#include <cstdint>
#include <sys/mman.h>
#include <unistd.h>

// Returns bytes advised. WILLNEED admits a range; DONTNEED releases clean pages of a file mapping.
std::size_t advise_range(void * base, std::size_t map_size, std::size_t begin, std::size_t end, int advice) {
    const std::size_t page = (std::size_t) sysconf(_SC_PAGESIZE);
    begin = begin / page * page;
    end   = (end + page - 1) / page * page;
    if (end > map_size) end = map_size;
    if (begin >= end) return 0;
    if (posix_madvise((char *) base + begin, end - begin, advice) != 0) return 0;
    return end - begin;
}
