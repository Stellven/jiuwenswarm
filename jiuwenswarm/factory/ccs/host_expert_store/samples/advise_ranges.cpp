// Illustration: caller has already proved ownership of a live regular-file mapping.
#include <cstddef>
#include <cstdint>
#include <sys/mman.h>
#include <unistd.h>

// Preserve errno on syscall failure so the caller can report it and use stock.
bool advise_range(void * base, std::size_t mapped, std::size_t begin, std::size_t end, int advice) {
    const long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0 || !base || begin >= end || end > mapped) return false;
    const std::size_t page = static_cast<std::size_t>(page_size);
    if (reinterpret_cast<std::uintptr_t>(base) % page) return false;
    begin -= begin % page;
    const auto padding = (page - end % page) % page;
    if (padding > mapped - end) return false;
    return madvise(static_cast<char *>(base) + begin, end + padding - begin, advice) == 0;
}
