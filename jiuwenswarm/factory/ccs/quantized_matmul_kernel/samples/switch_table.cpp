// Illustration to adapt: a host-only override table read once, consulted by every decision site.
#include <cstddef>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

constexpr int kernel_ceiling = 8;   // MMVQ_MAX_BATCH_SIZE

struct override_row { std::string type; int cc; int max_vector_batch; };

static std::vector<override_row> parse_table(const char * text) {
    std::vector<override_row> rows;
    std::string s = text ? text : "";
    std::size_t pos = 0;
    while (pos < s.size()) {
        std::size_t end = s.find(',', pos);
        if (end == std::string::npos) end = s.size();
        const std::string item = s.substr(pos, end - pos);
        const std::size_t a = item.find(':'), b = item.rfind(':');
        if (a != std::string::npos && b != a) {
            const int cc = std::atoi(item.substr(a + 1, b - a - 1).c_str());
            const int v  = std::atoi(item.substr(b + 1).c_str());
            if (v >= 1 && v <= kernel_ceiling) rows.push_back({item.substr(0, a), cc, v});
        }
        pos = end + 1;
    }
    return rows;
}

// Evaluated once; both decision functions and the fusion check call it.
int max_vector_batch(const char * type, int cc, int stock_value) {
    static const char * gate = std::getenv("LLAMA_QMM_SWITCH");
    static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
    if (!enabled) return stock_value;
    static const std::vector<override_row> rows = parse_table(std::getenv("LLAMA_QMM_SWITCH_TABLE"));
    for (const auto & row : rows) {
        if (row.cc == cc && row.type == type) return row.max_vector_batch;
    }
    return stock_value;
}
