// Private Bluezone worker, linked with the candidate's original common.cpp.o.
// GNU --wrap scopes model ownership to this executable. No installed library changes.
// One thread runs a complete llama-server lifetime for each visit. Only the GGUF
// weights survive. All CLI arguments come from the isolated Lab's allowlisted launcher.
#include "llama.h"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>
#include <thread>
#include <unistd.h>
#include <vector>

int llama_server(int argc, char ** argv);
void llama_server_terminate();

namespace {
llama_model * weights = nullptr;
llama_context * active = nullptr;
std::string model_path;
int loads = 0, contexts = 0, resets = 0, releases = 0;
double load_ms = 0;

void check(bool ok) {
    if (!ok) std::_Exit(70);
}
}

extern "C" {
llama_model * __real_llama_model_load_from_file(const char *, llama_model_params);
void __real_llama_model_free(llama_model *);
llama_context * __real_llama_init_from_model(llama_model *, llama_context_params);
void __real_llama_free(llama_context *);

llama_model * __wrap_llama_model_load_from_file(const char * path, llama_model_params params) {
    check(path && path == model_path && !active && contexts == releases);
    check(!params.no_alloc && !params.vocab_only && !params.load_mtp);
    if (!weights) {
        const auto start = std::chrono::steady_clock::now();
        weights = __real_llama_model_load_from_file(path, params);
        check(weights != nullptr);
        ++loads;
        load_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
    }
    return weights;
}

void __wrap_llama_model_free(llama_model * model) {
    // common_init_result relinquishes its loan after destroying the context.
    check(weights && model == weights && !active && resets == releases + 1);
    ++releases;
}

llama_context * __wrap_llama_init_from_model(llama_model * model, llama_context_params params) {
    check(model == weights && !active && contexts == resets);
    active = __real_llama_init_from_model(model, params);
    check(active && llama_get_memory(active) &&
          llama_memory_seq_pos_max(llama_get_memory(active), 0) == -1);
    ++contexts;
    return active;
}

void __wrap_llama_free(llama_context * ctx) {
    check(active && ctx == active);
    __real_llama_free(ctx);
    active = nullptr;
    ++resets;
}
}

int main(int argc, char ** argv) {
    check(argc == 2);
    model_path = argv[1];
    // Reserve the original stdout for the post-shutdown receipt.
    FILE * receipt = fdopen(dup(STDOUT_FILENO), "w");
    check(receipt && dup2(STDERR_FILENO, STDOUT_FILENO) != -1);
    std::string line;
    int visits = 0;
    while (std::getline(std::cin, line)) {
        check(line == "visit");
        std::vector<std::string> args{"llama-server"};
        while (std::getline(std::cin, line) && !line.empty()) {
            check(args.size() < 128 && line.size() <= 4096);
            args.push_back(line);
        }
        check(std::cin.good() && args.size() > 2 && args[1] == "-m" && args[2] == model_path);
        std::vector<char *> cmd;
        for (auto & arg : args) cmd.push_back(arg.data());
        cmd.push_back(nullptr);
        std::thread server([&] {
            check(llama_server(static_cast<int>(args.size()), cmd.data()) == 0);
        });
        check(std::getline(std::cin, line) && line == "finish");
        llama_server_terminate();
        server.join();
        ++visits;
        check(loads == 1 && contexts == visits && resets == visits && releases == visits && !active);
        std::fprintf(receipt, "{\"loads\":%d,\"contexts\":%d,\"resets\":%d,\"load_ms\":%.4f}\n",
                     loads, contexts, resets, load_ms);
        std::fflush(receipt);
        load_ms = 0;
    }
    if (weights) __real_llama_model_free(weights);
    std::fclose(receipt);
    return 0;
}
