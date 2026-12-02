// delve-stt: speech to text for the Delve backend (D-66).
//
// One Parakeet model (whisper.cpp's libparakeet, CPU only) is loaded once and kept in
// memory. systemd holds the socket (delve-stt.socket, root:delve 0660) and starts this
// program on the first connection; it answers one request per connection, one at a time:
//
//   -> {"op":"transcribe","bytes":N,"max_s":60}\n   then exactly N bytes of audio
//   <- {"ok":true,"data":{"text":"...","seconds":13.9,"ms":512}}\n
//   -> {"op":"health"}\n
//   <- {"ok":true,"data":{"model":"...","threads":8,"version":"1","parakeet":"..."}}\n
//   <- {"ok":false,"error":"bad_request|too_large|bad_audio|too_long|failed","message":"..."}\n
//
// The audio is anything miniaudio decodes (WAV, FLAC, MP3, Ogg Vorbis), at any rate, mono
// or stereo: it is mixed down and resampled to 16 kHz. Nothing is written to disk and the
// text is never logged - the journal gets the length, the time and the character count.
//
// Without systemd: --socket PATH binds the socket itself; --file PATH transcribes one file
// and prints the answer line (no socket at all).

#include "common-whisper.h"
#include "json.hpp"
#include "parakeet.h"

#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <string>
#include <thread>
#include <vector>

using json = nlohmann::json;

namespace {

constexpr const char * VERSION = "1";
constexpr int LISTEN_FDS_START = 3;     // sd_listen_fds(3): the first passed descriptor
constexpr size_t MAX_HEADER = 1024;     // the request line
constexpr int IO_TIMEOUT_S = 15;        // a client that stops sending or reading
constexpr int DRAIN_TIMEOUT_S = 2;      // after an early answer: the rest of the body
constexpr size_t DRAIN_MAX = 64u << 20;
constexpr double MIN_SECONDS = 0.2;     // shorter than this is silence: empty text

struct Options {
    std::string model;
    std::string socket_path;
    std::string file;
    int threads = 8;
    double max_seconds = 120.0;
    size_t max_bytes = 16u << 20;
    int idle_exit_s = 0;  // 0: stay loaded until stopped
};

struct Error {
    const char * code = "failed";
    std::string message;
};

void say(const char * fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fputs("delve-stt: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

// libparakeet and ggml talk a lot while loading; the journal gets their warnings only
void quiet_log(enum ggml_log_level level, const char * text, void * /*user*/) {
    if (level == GGML_LOG_LEVEL_WARN || level == GGML_LOG_LEVEL_ERROR) {
        fputs(text, stderr);
    }
}

void usage(const char * argv0) {
    fprintf(stderr,
            "usage: %s --model FILE [--threads N] [--max-seconds S] [--max-bytes N]\n"
            "          [--idle-exit S] [--socket PATH | --file AUDIO]\n"
            "  started by delve-stt.socket it takes the socket from systemd;\n"
            "  --socket binds one itself, --file answers once for a file and exits\n",
            argv0);
}

bool to_int(const char * s, long lo, long hi, long & out) {
    char * end = nullptr;
    errno = 0;
    const long v = std::strtol(s, &end, 10);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return false;
    }
    out = v;
    return true;
}

bool parse_args(int argc, char ** argv, Options & o) {
    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        if (arg == "--version") {
            printf("delve-stt %s, parakeet %s\n", VERSION, parakeet_version());
            exit(0);
        }
        if (arg == "-h" || arg == "--help") {
            usage(argv[0]);
            exit(0);
        }
        if (i + 1 >= argc) {
            say("%s needs a value", arg.c_str());
            return false;
        }
        const char * value = argv[++i];
        long n = 0;
        if (arg == "--model") {
            o.model = value;
        } else if (arg == "--socket") {
            o.socket_path = value;
        } else if (arg == "--file") {
            o.file = value;
        } else if (arg == "--threads" && to_int(value, 1, 256, n)) {
            o.threads = (int) n;
        } else if (arg == "--max-seconds" && to_int(value, 1, 3600, n)) {
            o.max_seconds = (double) n;
        } else if (arg == "--max-bytes" && to_int(value, 1024, 256L << 20, n)) {
            o.max_bytes = (size_t) n;
        } else if (arg == "--idle-exit" && to_int(value, 0, 86400, n)) {
            o.idle_exit_s = (int) n;
        } else {
            say("bad option or value: %s %s", arg.c_str(), value);
            return false;
        }
    }
    if (o.model.empty()) {
        say("--model is required");
        return false;
    }
    return true;
}

// collapse runs of white space, trim both ends
std::string tidy(const std::string & s) {
    std::string out;
    out.reserve(s.size());
    bool space = false;
    for (const char c : s) {
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            space = !out.empty();
            continue;
        }
        if (space) {
            out += ' ';
            space = false;
        }
        out += c;
    }
    return out;
}

double round2(double v) { return std::round(v * 100.0) / 100.0; }

bool transcribe(parakeet_context * ctx, int threads, const std::vector<char> & audio,
                double max_s, json & data, Error & err) {
    const auto t0 = std::chrono::steady_clock::now();
    std::vector<float> pcm;
    std::vector<std::vector<float>> unused_stereo;
    if (audio.empty() || !read_audio_data(audio.data(), audio.size(), pcm, unused_stereo, false)) {
        err = {"bad_audio", "the audio could not be decoded"};
        return false;
    }
    if (pcm.empty()) {
        err = {"bad_audio", "the audio has no samples"};
        return false;
    }
    const double seconds = double(pcm.size()) / PARAKEET_SAMPLE_RATE;
    if (seconds > max_s) {
        char msg[96];
        snprintf(msg, sizeof msg, "%.1f s of audio, at most %.0f s", seconds, max_s);
        err = {"too_long", msg};
        return false;
    }
    std::string text;
    if (seconds >= MIN_SECONDS) {
        parakeet_full_params params = parakeet_full_default_params(PARAKEET_SAMPLING_GREEDY);
        params.n_threads = threads;
        if (parakeet_full(ctx, params, pcm.data(), (int) pcm.size()) != 0) {
            err = {"failed", "recognition failed"};
            return false;
        }
        const int n = parakeet_full_n_segments(ctx);
        for (int i = 0; i < n; ++i) {
            const char * segment = parakeet_full_get_segment_text(ctx, i);
            if (segment != nullptr) {
                text += segment;
                text += ' ';
            }
        }
    }
    const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                        std::chrono::steady_clock::now() - t0).count();
    data = {{"text", tidy(text)}, {"seconds", round2(seconds)}, {"ms", (long long) ms}};
    return true;
}

std::string reply_ok(const json & data) {
    // invalid UTF-8 from the model must not cost the whole answer
    return json{{"ok", true}, {"data", data}}.dump(-1, ' ', false, json::error_handler_t::replace) + "\n";
}

std::string reply_error(const Error & err) {
    return json{{"ok", false}, {"error", err.code}, {"message", err.message}}
               .dump(-1, ' ', false, json::error_handler_t::replace) + "\n";
}

bool send_all(int fd, const std::string & s) {
    size_t off = 0;
    while (off < s.size()) {
        const ssize_t n = send(fd, s.data() + off, s.size() - off, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        off += (size_t) n;
    }
    return true;
}

// Reads up to the first newline; what came after it is the start of the body.
bool read_header(int fd, std::string & line, std::vector<char> & rest) {
    std::string acc;
    char buf[4096];
    for (;;) {
        const ssize_t n = recv(fd, buf, sizeof buf, 0);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            return false;
        }
        acc.append(buf, (size_t) n);
        const size_t pos = acc.find('\n');
        if (pos != std::string::npos) {
            if (pos > MAX_HEADER) {
                return false;
            }
            line.assign(acc, 0, pos);
            rest.assign(acc.begin() + (std::ptrdiff_t) pos + 1, acc.end());
            return true;
        }
        if (acc.size() > MAX_HEADER) {
            return false;
        }
    }
}

bool read_body(int fd, std::vector<char> & body, size_t total) {
    if (body.size() > total) {
        return false;
    }
    const size_t have = body.size();
    body.resize(total);
    size_t off = have;
    while (off < total) {
        const ssize_t n = recv(fd, body.data() + off, total - off, 0);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            return false;
        }
        off += (size_t) n;
    }
    return true;
}

std::string base_name(const std::string & path) {
    const size_t slash = path.find_last_of('/');
    return slash == std::string::npos ? path : path.substr(slash + 1);
}

// `consumed`: the whole request was read (else the caller drains the rest, so that the
// client is not reset before it reads the answer)
std::string answer(int fd, parakeet_context * ctx, const Options & o, bool & consumed) {
    consumed = false;
    std::string line;
    std::vector<char> body;
    if (!read_header(fd, line, body)) {
        say("request: no request line");
        return reply_error({"bad_request", "expected one JSON line"});
    }
    const json req = json::parse(line, nullptr, false);
    if (req.is_discarded() || !req.is_object() || !req.contains("op") || !req["op"].is_string()) {
        say("request: not a JSON object with an op");
        return reply_error({"bad_request", "expected {\"op\": ...}"});
    }
    const std::string op = req["op"];
    if (op == "health") {
        consumed = body.empty();
        return reply_ok({{"model", base_name(o.model)},
                         {"threads", o.threads},
                         {"max_s", o.max_seconds},
                         {"version", VERSION},
                         {"parakeet", parakeet_version()}});
    }
    if (op != "transcribe") {
        say("request: unknown op");
        return reply_error({"bad_request", "unknown op"});
    }
    if (!req.contains("bytes") || !req["bytes"].is_number_unsigned()) {
        return reply_error({"bad_request", "bytes: the length of the audio"});
    }
    const uint64_t bytes = req["bytes"];
    if (bytes == 0 || bytes > o.max_bytes) {
        say("transcribe error=too_large bytes=%llu", (unsigned long long) bytes);
        return reply_error({"too_large", "at most " + std::to_string(o.max_bytes) + " bytes"});
    }
    double max_s = o.max_seconds;
    if (req.contains("max_s") && req["max_s"].is_number() && req["max_s"].get<double>() > 0) {
        max_s = std::min(max_s, req["max_s"].get<double>());
    }
    if (!read_body(fd, body, (size_t) bytes)) {
        say("transcribe error=bad_request bytes=%llu (short or long body)", (unsigned long long) bytes);
        return reply_error({"bad_request", "the body is not the announced length"});
    }
    consumed = true;
    json data;
    Error err;
    if (!transcribe(ctx, o.threads, body, max_s, data, err)) {
        say("transcribe error=%s bytes=%llu", err.code, (unsigned long long) bytes);
        return reply_error(err);
    }
    say("transcribe seconds=%.2f ms=%lld chars=%zu", data["seconds"].get<double>(),
        data["ms"].get<long long>(), data["text"].get<std::string>().size());
    return reply_ok(data);
}

// the socket systemd passed (LISTEN_PID/LISTEN_FDS), or -1
int systemd_socket() {
    const char * pid = getenv("LISTEN_PID");
    const char * fds = getenv("LISTEN_FDS");
    long p = 0, n = 0;
    if (pid == nullptr || fds == nullptr || !to_int(pid, 1, 1L << 30, p) || !to_int(fds, 0, 64, n)) {
        return -1;
    }
    if ((pid_t) p != getpid() || n != 1) {
        say("expected exactly one socket from systemd, got %ld", n);
        return -1;
    }
    unsetenv("LISTEN_PID");
    unsetenv("LISTEN_FDS");
    unsetenv("LISTEN_FDNAMES");
    fcntl(LISTEN_FDS_START, F_SETFD, FD_CLOEXEC);
    return LISTEN_FDS_START;
}

int bind_socket(const std::string & path) {
    sockaddr_un addr{};
    if (path.size() >= sizeof addr.sun_path) {
        say("socket path too long: %s", path.c_str());
        return -1;
    }
    struct stat st{};
    if (lstat(path.c_str(), &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) {
            say("%s exists and is not a socket", path.c_str());
            return -1;
        }
        unlink(path.c_str());
    }
    const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        say("socket: %s", strerror(errno));
        return -1;
    }
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path.c_str(), path.size() + 1);
    if (bind(fd, (sockaddr *) &addr, sizeof addr) != 0 || listen(fd, 16) != 0) {
        say("bind %s: %s", path.c_str(), strerror(errno));
        close(fd);
        return -1;
    }
    chmod(path.c_str(), 0660);
    return fd;
}

// what is left of a request answered early, read and dropped - bounded in time and size
void drain(int fd) {
    const timeval tv{DRAIN_TIMEOUT_S, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    char buf[65536];
    size_t total = 0;
    while (total < DRAIN_MAX) {
        const ssize_t n = recv(fd, buf, sizeof buf, 0);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            return;
        }
        total += (size_t) n;
    }
}

bool read_file(const std::string & path, std::vector<char> & out) {
    std::ifstream f(path, std::ios::binary);
    if (!f) {
        return false;
    }
    out.assign(std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>());
    return true;
}

}  // namespace

int main(int argc, char ** argv) {
    Options o;
    if (!parse_args(argc, argv, o)) {
        usage(argv[0]);
        return 2;
    }
    signal(SIGPIPE, SIG_IGN);
    parakeet_log_set(quiet_log, nullptr);
    ggml_backend_load_all();

    int listen_fd = -1;
    if (o.file.empty()) {
        listen_fd = systemd_socket();
        if (listen_fd < 0 && !o.socket_path.empty()) {
            listen_fd = bind_socket(o.socket_path);
        }
        if (listen_fd < 0) {
            say("no socket: start it through delve-stt.socket, or give --socket or --file");
            return 2;
        }
    }

    const auto t0 = std::chrono::steady_clock::now();
    parakeet_context_params cparams = parakeet_context_default_params();
    cparams.use_gpu = false;
    parakeet_context * ctx = parakeet_init_from_file_with_params(o.model.c_str(), cparams);
    if (ctx == nullptr) {
        say("cannot load the model %s", o.model.c_str());
        return 1;
    }
    const auto load_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                             std::chrono::steady_clock::now() - t0).count();
    const unsigned hw = std::thread::hardware_concurrency();
    if (hw > 0 && (unsigned) o.threads > hw) {
        o.threads = (int) hw;
    }

    if (!o.file.empty()) {
        std::vector<char> audio;
        if (!read_file(o.file, audio)) {
            say("cannot read %s", o.file.c_str());
            parakeet_free(ctx);
            return 1;
        }
        json data;
        Error err;
        const bool ok = transcribe(ctx, o.threads, audio, o.max_seconds, data, err);
        fputs(ok ? reply_ok(data).c_str() : reply_error(err).c_str(), stdout);
        parakeet_free(ctx);
        return ok ? 0 : 1;
    }

    say("ready: model %s loaded in %lld ms, %d threads", base_name(o.model).c_str(),
        (long long) load_ms, o.threads);
    for (;;) {
        pollfd pfd{listen_fd, POLLIN, 0};
        const int timeout_ms = o.idle_exit_s > 0 ? o.idle_exit_s * 1000 : -1;
        const int pr = poll(&pfd, 1, timeout_ms);
        if (pr < 0) {
            if (errno == EINTR) {
                continue;
            }
            say("poll: %s", strerror(errno));
            break;
        }
        if (pr == 0) {
            say("idle for %d s: exiting (the socket starts it again)", o.idle_exit_s);
            break;
        }
        const int fd = accept4(listen_fd, nullptr, nullptr, SOCK_CLOEXEC);
        if (fd < 0) {
            if (errno != EINTR && errno != ECONNABORTED && errno != EAGAIN) {
                say("accept: %s", strerror(errno));
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            continue;
        }
        const timeval tv{IO_TIMEOUT_S, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
        bool consumed = false;
        const std::string reply = answer(fd, ctx, o, consumed);
        if (!send_all(fd, reply)) {
            say("the client left before the answer");
        } else if (!consumed) {
            shutdown(fd, SHUT_WR);
            drain(fd);
        }
        close(fd);
    }
    parakeet_free(ctx);
    return 0;
}
