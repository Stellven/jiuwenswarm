// Illustration to adapt: admit a tensor into the repack cap before selecting or allocating its backing buffer.
#include <cstddef>

struct repack_ledger {
    std::size_t cap_bytes   = 0;   // min(requested, admitted)
    std::size_t used_bytes  = 0;
    std::size_t tensors     = 0;
    std::size_t fallbacks   = 0;

    // A repacked tensor is a heap copy: charge its full size, or keep the plain layout.
    bool admit(std::size_t tensor_bytes) {
        if (used_bytes > cap_bytes || tensor_bytes > cap_bytes - used_bytes) {
            ++fallbacks;
            return false;
        }
        used_bytes += tensor_bytes;
        ++tensors;
        return true;
    }
    void release(std::size_t tensor_bytes) { used_bytes -= tensor_bytes; }
};
