// A stand-in for libparakeet, for tests/test_delve_stt.py only (DELVE_STT_TEST=ON builds
// delve-stt-fake from delve-stt.cpp and this file). The "model" is any readable file; the
// "text" tells what reached the model, so the tests can check decoding and resampling:
// "<samples> samples" - or a fixed answer when the audio is exactly 3 s long, to check
// that the text comes back as it is.

#include "parakeet.h"

#include <cstdio>
#include <string>

namespace {
struct fake_context { int samples = 0; std::string text; };
fake_context g_ctx;
}  // namespace

extern "C" {

const char * parakeet_version(void) { return "fake"; }

void parakeet_log_set(ggml_log_callback, void *) {}

struct parakeet_context_params parakeet_context_default_params(void) {
    return parakeet_context_params{true, 0};
}

struct parakeet_full_params parakeet_full_default_params(enum parakeet_sampling_strategy strategy) {
    parakeet_full_params p{};
    p.strategy = strategy;
    p.n_threads = 1;
    return p;
}

struct parakeet_context * parakeet_init_from_file_with_params(const char * path, struct parakeet_context_params) {
    FILE * f = std::fopen(path, "rb");
    if (f == nullptr) {
        return nullptr;
    }
    std::fclose(f);
    return reinterpret_cast<parakeet_context *>(&g_ctx);
}

void parakeet_free(struct parakeet_context *) {}

int parakeet_full(struct parakeet_context *, struct parakeet_full_params, const float *, int n_samples) {
    g_ctx.samples = n_samples;
    g_ctx.text = n_samples == 3 * PARAKEET_SAMPLE_RATE
                     ? "  Nézd meg,  mennyi most a Balaton   vízállása "
                     : std::to_string(n_samples) + " samples";
    return 0;
}

int parakeet_full_n_segments(struct parakeet_context *) { return 2; }

const char * parakeet_full_get_segment_text(struct parakeet_context *, int i_segment) {
    return i_segment == 0 ? g_ctx.text.c_str() : "";
}

}  // extern "C"
