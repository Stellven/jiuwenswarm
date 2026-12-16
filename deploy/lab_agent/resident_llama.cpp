// Factory resident decode screen. Build against the admitted CUDA llama.cpp
// source and its matching shared libraries (tested with ba3c05f).
// c++ -O2 -std=c++17 -I"$SRC/include" -I"$SRC/ggml/include" -I"$SRC/vendor"
//     -I"$CUDA_HOME/include" resident_llama.cpp -L"$LIB" -L"$CUDA_HOME/lib64"
//     -lllama -lggml -lggml-base -lcudart -o resident-llama
#include <cuda_runtime_api.h>
#include <llama-cpp.h>
#include <nlohmann/json.hpp>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <cstring>
#include <iostream>
#include <set>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <vector>

namespace {
using json = nlohmann::json;
using Clock = std::chrono::steady_clock;

void require(bool ok, const char * reason) {
    if (!ok) {
        throw std::runtime_error(reason);
    }
}

double elapsed_ms(Clock::time_point start) {
    return std::chrono::duration<double, std::milli>(Clock::now() - start).count();
}

void emit(json event) {
    event["pid"] = getpid();
    std::cout << event.dump() << std::endl;
    require(std::cout.good(), "failed to write event");
}

int bounded(const json & value, int low, int high) {
    require(value.is_number_integer() && value >= low && value <= high, "invalid workload bounds");
    return value.get<int>();
}

struct Workload {
    std::string id, prompt;
    int n_predict, n_ctx;
};

std::vector<Workload> workloads(const json & contexts) {
    require(contexts.is_array() && !contexts.empty() && contexts.size() <= 8, "invalid contexts");
    std::vector<Workload> result;
    std::set<std::string> ids;
    for (const auto & row : contexts) {
        auto id = row.at("id").get<std::string>();
        auto prompt = row.at("prompt").get<std::string>();
        require(!id.empty() && id.size() <= 64 && std::isalnum(static_cast<unsigned char>(id.front())) &&
                ids.insert(id).second, "invalid or duplicate context ID");
        for (unsigned char c : id) {
            require(std::isalnum(c) || c == '.' || c == '_' || c == '-', "invalid context ID");
        }
        require(!prompt.empty() && prompt.size() <= 65536, "invalid prompt");
        result.push_back({id, prompt, bounded(row.at("n_predict"), 2, 128), bounded(row.at("n_ctx"), 32, 8192)});
    }
    return result;
}

std::string gpu_uuid() {
    int count = 0;
    cudaDeviceProp device{};
    require(cudaGetDeviceCount(&count) == cudaSuccess && count == 1 &&
            cudaGetDeviceProperties(&device, 0) == cudaSuccess && std::strstr(device.name, "GB10"),
            "expected a single visible GB10");
    std::string uuid = "GPU-";
    const char * hex = "0123456789abcdef";
    for (int i = 0; i < 16; ++i) {
        if (i == 4 || i == 6 || i == 8 || i == 10) {
            uuid += '-';
        }
        const auto byte = static_cast<unsigned char>(device.uuid.bytes[i]);
        uuid += hex[byte >> 4];
        uuid += hex[byte & 15];
    }
    return uuid;
}

// Observe the graph selected by llama.cpp. Returning false on the scheduler's
// query keeps the graph intact, without requesting a fence for each tensor.
// Count an observation only after the corresponding decode has synchronized.
struct Attention {
    ggml_backend_buffer_type_t cuda;
    int standard = 0, flash = 0;
    bool misplaced = false;

    static bool observe(ggml_tensor * tensor, bool ask, void * user) {
        auto & ops = *static_cast<Attention *>(user);
        if (!ask) {
            return true;
        }
        if (tensor->op == GGML_OP_FLASH_ATTN_EXT) {
            ++ops.flash;
        } else if (tensor->op == GGML_OP_SOFT_MAX && std::strncmp(tensor->name, "kq_soft_max-", 12) == 0) {
            ++ops.standard;
        } else {
            return false;
        }
        if (!tensor->buffer || ggml_backend_buffer_get_type(tensor->buffer) != ops.cuda) {
            ops.misplaced = true;
        }
        return false;
    }
};

llama_token greedy(llama_context * ctx, int vocab_size) {
    const float * logits = llama_get_logits_ith(ctx, -1);
    require(logits && vocab_size > 0, "missing output logits");
    llama_token best = 0;
    for (int i = 0; i < vocab_size; ++i) {
        require(std::isfinite(logits[i]), "nonfinite output logits");
        if (logits[i] > logits[best]) {
            best = i;
        }
    }
    return best;
}

json visit(llama_model * model, ggml_backend_dev_t device, const Workload & work,
           const std::string & variant, int iteration, std::vector<llama_token> prompt) {
    // Only the weights survive this call. A new context rebuilds the graph,
    // work buffers and KV layout even on the two adjacent candidate visits.
    const bool flash = variant == "flash";
    Attention ops{ggml_backend_dev_buffer_type(device)};
    auto params = llama_context_default_params();
    params.n_ctx = work.n_ctx;
    params.n_batch = work.n_ctx;
    params.flash_attn_type = flash ? LLAMA_FLASH_ATTN_TYPE_ENABLED : LLAMA_FLASH_ATTN_TYPE_DISABLED;
    params.cb_eval = Attention::observe;
    params.cb_eval_user_data = &ops;
    llama_context_ptr ctx(llama_init_from_model(model, params));
    require(ctx && llama_get_memory(ctx.get()) && llama_memory_seq_pos_max(llama_get_memory(ctx.get()), 0) == -1,
            "context initialization or KV reset failed");

    const int vocab_size = llama_vocab_n_tokens(llama_model_get_vocab(model));
    const int layers = llama_model_n_layer(model);
    require(llama_decode(ctx.get(), llama_batch_get_one(prompt.data(), prompt.size())) == 0, "prefill failed");
    llama_synchronize(ctx.get());
    std::vector<llama_token> tokens{greedy(ctx.get(), vocab_size)};
    std::vector<double> samples;
    ops = Attention{ops.cuda};  // exclude prefill from activation and timings
    for (int i = 1; i < work.n_predict; ++i) {
        auto batch = llama_batch_get_one(&tokens.back(), 1);
        const auto start = Clock::now();
        require(llama_decode(ctx.get(), batch) == 0, "decode failed");
        llama_synchronize(ctx.get());
        samples.push_back(elapsed_ms(start));
        require(!ops.misplaced && ops.standard == (flash ? 0 : layers * i) && ops.flash == (flash ? layers * i : 0),
                "unexpected CUDA attention graph");
        tokens.push_back(greedy(ctx.get(), vocab_size));
    }
    return {{"event", "visit"}, {"context", work.id}, {"variant", variant}, {"iteration", iteration},
            {"prompt_tokens", prompt.size()}, {"tokens", tokens}, {"decode_ms", samples},
            {"attention_ops", ops.standard}, {"flash_ops", ops.flash}, {"reset", "new_context"}, {"graph", "rebuilt"}};
}

void run(const char * path, const json & plan) {
    const auto start = Clock::now();
    const int rounds = bounded(plan.at("rounds"), 1, 10);
    const auto contexts = workloads(plan.at("contexts"));
    std::vector<std::string> order{"standard", "flash", "flash", "standard"};
    if (plan.at("mode") == "isolated") {
        require(rounds == 1 && (plan.at("variant") == "standard" || plan.at("variant") == "flash"),
                "invalid isolated reference");
        order = {plan.at("variant").get<std::string>()};
    } else {
        require(plan.at("mode") == "resident" && !plan.contains("variant"), "invalid resident mode");
    }

    const auto uuid = gpu_uuid();
    llama_log_set([](ggml_log_level level, const char * message, void *) {
        if (level == GGML_LOG_LEVEL_WARN || level == GGML_LOG_LEVEL_ERROR) {
            std::cerr << message;
        }
    }, nullptr);
    llama_backend_init();
    ggml_backend_dev_t devices[] = {ggml_backend_dev_by_name("CUDA0"), nullptr};
    require(devices[0], "missing CUDA backend");
    auto params = llama_model_default_params();
    params.devices = devices;
    params.n_gpu_layers = -1;
    params.split_mode = LLAMA_SPLIT_MODE_NONE;
    const auto loading = Clock::now();
    // The explicit one-file split list prevents discovery of unsealed shards.
    llama_model_ptr model(llama_model_load_from_splits(&path, 1, params));
    require(model && cudaDeviceSynchronize() == cudaSuccess, "weight load failed");
    emit({{"event", "load"}, {"gpu_uuid", uuid}, {"load_ms", elapsed_ms(loading)}});
    require(llama_model_has_decoder(model.get()) && !llama_model_has_encoder(model.get()) &&
            !llama_model_is_recurrent(model.get()) && !llama_model_is_hybrid(model.get()) &&
            llama_model_n_layer(model.get()) > 0, "expected a decoder-only transformer");

    json warmup_ms = json::object();
    int visits = 0;
    for (const auto & work : contexts) {
        std::vector<llama_token> prompt(work.n_ctx);
        const int n = llama_tokenize(llama_model_get_vocab(model.get()), work.prompt.data(), work.prompt.size(),
                                     prompt.data(), work.n_ctx, true, true);
        require(n > 0 && n <= work.n_ctx - work.n_predict + 1, "prompt and decode exceed context");
        prompt.resize(n);
        // Warm every requested kernel once before timing any arm. Disposable
        // contexts pay the one-off CUDA startup cost and verify activation.
        if (warmup_ms.empty()) {
            Workload warm = work;
            warm.n_predict = std::min(3, work.n_ctx - n + 1);
            for (const auto & variant : order) {
                if (!warmup_ms.contains(variant)) {
                    const auto begin = Clock::now();
                    visit(model.get(), devices[0], warm, variant, 0, prompt);
                    warmup_ms[variant] = elapsed_ms(begin);
                }
            }
        }
        for (int r = 0; r < rounds; ++r) {
            for (const auto & variant : order) {
                emit(visit(model.get(), devices[0], work, variant, ++visits, prompt));
            }
        }
    }
    model.reset();
    llama_backend_free();
    emit({{"event", "done"}, {"visits", visits}, {"model_loads", 1},
          {"warmup_ms", warmup_ms}, {"total_ms", elapsed_ms(start)}});
}
}  // namespace

int main(int argc, char ** argv) {
    try {
        require(argc == 2, "usage: resident-llama MODEL_PATH");
        run(argv[1], json::parse(std::cin));
        return 0;
    } catch (const json::exception &) {
        std::cerr << "invalid resident comparison plan\n";
    } catch (const std::exception & e) {
        std::cerr << e.what() << '\n';
    }
    return 1;
}
