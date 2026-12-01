// Illustration: consult a validated, immutable host table in a dispatch predicate.
// Parse the whole table at setup. Reject duplicates, malformed fields and excess rows.
#include <cstddef>

struct override_row { int type, cc, max_vector_batch; };

int vector_limit(const override_row * rows, std::size_t count, int type, int device_cc,
                 int stock_value, int compiled_ceiling) noexcept {
    for (std::size_t i = 0; i < count; ++i) {
        const auto & row = rows[i];
        if (row.type == type && row.cc == device_cc) {
            if (row.max_vector_batch < 1 || row.max_vector_batch > compiled_ceiling)
                return stock_value;
            return row.max_vector_batch;
        }
    }
    return stock_value;
}
