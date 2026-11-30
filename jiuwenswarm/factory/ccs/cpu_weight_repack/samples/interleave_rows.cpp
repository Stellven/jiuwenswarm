// Illustration to adapt: interleave the quantized bytes of four rows by a fixed chunk size.
#include <cstddef>
#include <cstdint>
#include <cstring>

constexpr int ROWS = 4;
constexpr int QS_BYTES = 64;   // QK_K/8 uint16 values of block_iq2_xxs

// out holds ROWS * QS_BYTES bytes. Chunk i of the output comes from row i % ROWS, source offset (i / ROWS) * interleave.
void interleave_qs(std::uint8_t * out, const std::uint8_t * const in[ROWS], int interleave) {
    const int chunks = ROWS * QS_BYTES / interleave;
    for (int i = 0; i < chunks; ++i) {
        const int src_row    = i % ROWS;
        const int src_offset = (i / ROWS) * interleave;
        std::memcpy(out + (std::size_t) i * interleave, in[src_row] + src_offset, (std::size_t) interleave);
    }
}
