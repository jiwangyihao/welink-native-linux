#define _GNU_SOURCE
/* Temporary private rina graph native owner. No default/named connection, hardware,
 * Pulse, discovery, session manager, or activation without --serve. The controller
 * supplies a hash-verified, read-only WAV FD and exact server identity. This owns
 * non-lingering native TX/RX objects and links for its bounded lifetime. */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <pipewire/pipewire.h>
#include <pipewire/filter.h>

#define TX "tier0.synthetic.tx"
#define RX "tier0.synthetic.rx"
#define WRITER "tier0.synthetic.writer"
#define PROBE "tier0.synthetic.probe"
#define REMOTE "/run/tier0-media/pw/tier0-pw"
#define CONFIG "/run/tier0-media/config/native-client.conf"
#define MAX_PORTS 256
#define MAX_LINKS 256
#define RATE 48000u
#define NONE SPA_ID_INVALID

struct data;
struct port { bool live, input; uint32_t id, node; uint64_t serial; int channel; };
struct owned {
    struct data *d;
    struct pw_proxy *proxy;
    struct spa_hook listener;
    uint32_t id;
};
struct link {
    struct data *d;
    struct pw_proxy *proxy;
    struct spa_hook listener, object_listener;
    uint32_t id, output, input;
    uint64_t ticket, out_serial, in_serial;
};
struct filter {
    struct data *d;
    struct pw_filter *filter;
    struct spa_hook listener;
    void *ports[2];
    uint32_t id;
    bool input;
};
struct data {
    struct pw_main_loop *main;
    struct pw_loop *loop;
    struct pw_context *context;
    struct pw_core *core;
    struct pw_registry *registry;
    struct spa_hook core_listener, registry_listener;
    struct spa_source *timer, *control, *error_event;
    struct owned tx, rx;
    struct filter writer, probe;
    struct port ports[MAX_PORTS];
    struct link links[MAX_LINKS];
    int pending_sync;
    pid_t peer, parent;
    uint64_t peer_start, parent_start;
    double deadline, next_heartbeat;
    bool probing, ready, started, stopping, success;
    _Atomic(const char *) failure;
    _Atomic uint64_t frames, probe_frames, probe_nonzero;
    _Atomic unsigned probe_peak;
    const int16_t *samples;
    size_t sample_count, cursor;
    char input[512];
    size_t input_used;
};

static double clock_seconds(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0) return -1;
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}
static bool number(const char *s, uint64_t *out) {
    if (!s || !*s) return false;
    for (const char *p = s; *p; ++p) if (*p < '0' || *p > '9') return false;
    errno = 0;
    char *end;
    unsigned long long value = strtoull(s, &end, 10);
    if (errno || *end) return false;
    *out = value;
    return true;
}
static uint64_t start_ticks(pid_t pid) {
    char path[64], buf[4096];
    snprintf(path, sizeof(path), "/proc/%ld/stat", (long)pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0 || n == (ssize_t)sizeof(buf) - 1) return 0;
    buf[n] = 0;
    char *tail = strrchr(buf, ')'), *save = NULL;
    if (!tail || tail[1] != ' ') return 0;
    char *token = strtok_r(tail + 2, " ", &save);
    for (unsigned i = 0; token && i < 19; ++i) token = strtok_r(NULL, " ", &save);
    uint64_t value;
    return number(token, &value) ? value : 0;
}
static bool same_process(pid_t pid, uint64_t start) {
    if (!start || start_ticks(pid) != start) return false;
    char path[64];
    struct stat st;
    snprintf(path, sizeof(path), "/proc/%ld", (long)pid);
    return stat(path, &st) == 0 && st.st_uid == geteuid() && start_ticks(pid) == start;
}
static void fail(struct data *d, const char *why) {
    const char *unset = NULL;
    atomic_compare_exchange_strong(&d->failure, &unset, why);
    if (d->error_event) pw_loop_signal_event(d->loop, d->error_event);
}
static bool failed(struct data *d) { return atomic_load(&d->failure) != NULL; }
static void error_event(void *arg, uint64_t count) {
    (void)count;
    struct data *d = arg;
    if (failed(d)) pw_main_loop_quit(d->main);
}
static void sync_core(struct data *d) {
    if (d->pending_sync < 0 && !d->stopping && !failed(d)) {
        d->pending_sync = pw_core_sync(d->core, PW_ID_CORE, 0);
        if (d->pending_sync < 0) fail(d, "core synchronization failed");
    }
}
static struct port *find_port(struct data *d, uint32_t id) {
    for (unsigned i = 0; i < MAX_PORTS; ++i)
        if (d->ports[i].live && d->ports[i].id == id) return &d->ports[i];
    return NULL;
}
static void registry_global(void *arg, uint32_t id, uint32_t permissions,
                            const char *type, uint32_t version, const struct spa_dict *p) {
    (void)permissions; (void)version;
    struct data *d = arg;
    if (d->stopping || strcmp(type, PW_TYPE_INTERFACE_Port)) return;
    uint64_t node, serial;
    const char *direction = p ? spa_dict_lookup(p, PW_KEY_PORT_DIRECTION) : NULL;
    const char *channel = p ? spa_dict_lookup(p, "audio.channel") : NULL;
    if (!p || !number(spa_dict_lookup(p, PW_KEY_NODE_ID), &node) || node > UINT32_MAX ||
        !number(spa_dict_lookup(p, PW_KEY_OBJECT_SERIAL), &serial) || !serial ||
        !direction || (strcmp(direction, "in") && strcmp(direction, "out"))) {
        fail(d, "port registry identity incomplete"); return;
    }
    unsigned slot;
    for (slot = 0; slot < MAX_PORTS && d->ports[slot].live; ++slot) {}
    if (slot == MAX_PORTS) { fail(d, "port registry capacity exceeded"); return; }
    d->ports[slot] = (struct port){ true, !strcmp(direction, "in"), id, (uint32_t)node, serial,
        channel && !strcmp(channel, "FL") ? 0 : channel && !strcmp(channel, "FR") ? 1 :
        channel && !strcmp(channel, "MONO") ? 2 : -1 };
    sync_core(d);
}
static void registry_remove(void *arg, uint32_t id) {
    struct data *d = arg;
    if (d->stopping) return;
    if (id == d->tx.id || id == d->rx.id || id == d->writer.id ||
        (d->probing && id == d->probe.id)) fail(d, "owned graph node disappeared");
    struct port *port = find_port(d, id);
    if (port) {
        if (port->node == d->tx.id || port->node == d->rx.id || port->node == d->writer.id ||
            (d->probing && port->node == d->probe.id)) fail(d, "owned graph port disappeared");
        port->live = false;
    }
}
static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS, .global = registry_global, .global_remove = registry_remove
};
static void owned_bound(void *arg, uint32_t id) {
    struct owned *o = arg;
    if (o->id != NONE && o->id != id) fail(o->d, "native node rebound");
    o->id = id;
    sync_core(o->d);
}
static void owned_removed(void *arg) {
    struct owned *o = arg;
    if (!o->d->stopping) fail(o->d, "native owner object removed");
}
static void owned_error(void *arg, int seq, int res, const char *message) {
    (void)seq; (void)res; (void)message;
    fail(((struct owned *)arg)->d, "native adapter creation failed");
}
static const struct pw_proxy_events owned_events = {
    PW_VERSION_PROXY_EVENTS, .bound = owned_bound, .removed = owned_removed, .error = owned_error
};
static bool make_adapter(struct data *d, struct owned *o, bool source) {
    o->d = d; o->id = NONE;
    /* Apply the complete layout before registry publication. Optional adapter
     * auto-configuration can leave a raw interleaved port on older runtimes. */
    struct pw_properties *p = pw_properties_new(
        PW_KEY_FACTORY_NAME, "support.null-audio-sink",
        PW_KEY_NODE_NAME, source ? TX : RX,
        PW_KEY_NODE_DESCRIPTION, source ? "Rina synthetic TX" : "Rina synthetic RX",
        PW_KEY_MEDIA_CLASS, source ? "Audio/Source/Virtual" : "Audio/Sink",
        PW_KEY_OBJECT_LINGER, "false", "audio.rate", "48000", "audio.channels", "2",
        "audio.position", "[ FL FR ]", "node.group", "tier0.synthetic",
        "monitor.passthrough", source ? "true" : "false",
        "node.param.PortConfig", "{ direction = Input mode = dsp monitor = true control = false "
        "format = { mediaType = audio mediaSubtype = raw format = F32P rate = 48000 "
        "channels = 2 position = [ FL FR ] } }", NULL);
    if (!p) return false;
    o->proxy = pw_core_create_object(d->core, "adapter", PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, &p->dict, 0);
    pw_properties_free(p);
    if (!o->proxy) return false;
    pw_proxy_add_listener(o->proxy, &o->listener, &owned_events, o);
    return true;
}
static void filter_state(void *arg, enum pw_filter_state old, enum pw_filter_state state, const char *error) {
    (void)old; (void)error;
    struct filter *f = arg;
    if (f->d->stopping) return;
    if (state == PW_FILTER_STATE_ERROR || (state == PW_FILTER_STATE_UNCONNECTED && f->id != NONE)) {
        fail(f->d, "native filter disconnected"); return;
    }
    if (state == PW_FILTER_STATE_PAUSED || state == PW_FILTER_STATE_STREAMING) {
        uint32_t id = pw_filter_get_node_id(f->filter);
        if (f->id != NONE && f->id != id) fail(f->d, "native filter rebound");
        f->id = id;
        sync_core(f->d);
    }
}
static void process_audio(void *arg, struct spa_io_position *position) {
    struct filter *f = arg;
    struct data *d = f->d;
    if (position->clock.rate.num != 1 || position->clock.rate.denom != RATE ||
        position->clock.duration > UINT32_MAX) { fail(d, "unexpected processing format"); return; }
    uint32_t count = (uint32_t)position->clock.duration;
    float *left = pw_filter_get_dsp_buffer(f->ports[0], count);
    float *right = pw_filter_get_dsp_buffer(f->ports[1], count);
    if (!left || !right) { fail(d, "missing synthetic channel buffers"); return; }
    if (f->input) {
        uint64_t nonzero = 0;
        unsigned peak = atomic_load_explicit(&d->probe_peak, memory_order_relaxed);
        for (uint32_t i = 0; i < count; ++i) {
            if (!isfinite(left[i]) || !isfinite(right[i]) || left[i] != right[i] || fabsf(left[i]) > 1.0f) {
                fail(d, "probe channels do not preserve duplicated mono fixture"); return;
            }
            unsigned amplitude = (unsigned)(fabsf(left[i]) * 32768.0f);
            if (amplitude) ++nonzero;
            if (amplitude > peak) peak = amplitude;
        }
        atomic_store_explicit(&d->probe_peak, peak, memory_order_relaxed);
        atomic_fetch_add_explicit(&d->probe_frames, count, memory_order_relaxed);
        atomic_fetch_add_explicit(&d->probe_nonzero, nonzero, memory_order_relaxed);
    } else {
        size_t cursor = d->cursor;
        for (uint32_t i = 0; i < count; ++i) {
            float sample = (float)d->samples[cursor] * (1.0f / 32768.0f);
            left[i] = sample; right[i] = sample;
            if (++cursor == d->sample_count) cursor = 0;
        }
        d->cursor = cursor;
        atomic_fetch_add_explicit(&d->frames, count, memory_order_relaxed);
    }
}
static const struct pw_filter_events filter_events = {
    PW_VERSION_FILTER_EVENTS, .state_changed = filter_state, .process = process_audio
};
static bool make_filter(struct data *d, struct filter *f, bool input) {
    f->d = d; f->input = input; f->id = NONE;
    struct pw_properties *p = pw_properties_new(
        PW_KEY_NODE_NAME, input ? PROBE : WRITER,
        PW_KEY_MEDIA_CLASS, input ? "Stream/Input/Audio" : "Stream/Output/Audio",
        PW_KEY_MEDIA_TYPE, "Audio", PW_KEY_MEDIA_CATEGORY, input ? "Capture" : "Playback",
        PW_KEY_MEDIA_ROLE, "DSP", PW_KEY_NODE_AUTOCONNECT, "false",
        PW_KEY_NODE_DONT_RECONNECT, "true", "node.dont-fallback", "true",
        PW_KEY_NODE_RATE, "1/48000", PW_KEY_NODE_LATENCY, "1024/48000", NULL);
    if (!p) return false;
    f->filter = pw_filter_new(d->core, input ? PROBE : WRITER, p);
    if (!f->filter) return false;
    pw_filter_add_listener(f->filter, &f->listener, &filter_events, f);
    for (unsigned c = 0; c < 2; ++c) {
        p = pw_properties_new(PW_KEY_FORMAT_DSP, "32 bit float mono audio",
            PW_KEY_PORT_NAME, c ? (input ? "input_FR" : "output_FR") : (input ? "input_FL" : "output_FL"),
            "audio.channel", c ? "FR" : "FL", NULL);
        if (!p) return false;
        f->ports[c] = pw_filter_add_port(f->filter, input ? PW_DIRECTION_INPUT : PW_DIRECTION_OUTPUT,
            PW_FILTER_PORT_FLAG_MAP_BUFFERS, 0, p, NULL, 0);
        if (!f->ports[c]) return false;
    }
    return pw_filter_connect(f->filter, PW_FILTER_FLAG_INACTIVE | PW_FILTER_FLAG_RT_PROCESS, NULL, 0) >= 0;
}
static void link_bound(void *arg, uint32_t id) {
    struct link *l = arg;
    l->id = id;
    printf("{\"event\":\"link_bound\",\"ticket\":%llu,\"id\":%u}\n", (unsigned long long)l->ticket, id);
    fflush(stdout);
}
static void link_removed(void *arg) {
    struct link *l = arg;
    if (!l->d->stopping) {
        printf("{\"event\":\"link_removed\",\"ticket\":%llu,\"id\":%u}\n", (unsigned long long)l->ticket, l->id);
        fflush(stdout);
    }
    spa_hook_remove(&l->listener);
    spa_hook_remove(&l->object_listener);
    pw_proxy_destroy(l->proxy);
    l->proxy = NULL;
}
static void link_error(void *arg, int seq, int res, const char *message) {
    (void)seq; (void)res; (void)message;
    fail(((struct link *)arg)->d, "owned link request failed");
}
static void link_info(void *arg, const struct pw_link_info *info) {
    struct link *l = arg;
    if (info->state == PW_LINK_STATE_ERROR) fail(l->d, "owned link negotiation failed");
}
static const struct pw_proxy_events link_proxy_events = {
    PW_VERSION_PROXY_EVENTS, .bound = link_bound, .removed = link_removed, .error = link_error
};
static const struct pw_link_events link_events = { PW_VERSION_LINK_EVENTS, .info = link_info };
static void link_command(struct data *d, uint64_t v[5]) {
    if (!v[0] || v[1] > UINT32_MAX || v[3] > UINT32_MAX) { fail(d, "bad link command"); return; }
    struct port *out = find_port(d, (uint32_t)v[1]), *in = find_port(d, (uint32_t)v[3]);
    if (!out || !in || out->input || !in->input || out->serial != v[2] || in->serial != v[4] ||
        out->channel < 0 || in->channel < 0 ||
        (out->channel != in->channel && out->channel != 2 && in->channel != 2)) {
        fail(d, "link endpoint identity or channel changed"); return;
    }
    struct link *l = NULL;
    for (unsigned i = 0; i < MAX_LINKS; ++i) {
        if (d->links[i].proxy && (d->links[i].ticket == v[0] ||
            (d->links[i].output == v[1] && d->links[i].input == v[3]))) {
            fail(d, "duplicate link request"); return;
        }
        if (!d->links[i].proxy && !l) l = &d->links[i];
    }
    if (!l) { fail(d, "link capacity exceeded"); return; }
    *l = (struct link){ .d = d, .id = NONE, .ticket = v[0], .output = (uint32_t)v[1],
        .out_serial = v[2], .input = (uint32_t)v[3], .in_serial = v[4] };
    struct pw_properties *p = pw_properties_new(PW_KEY_OBJECT_LINGER, "false", NULL);
    if (!p) { fail(d, "link property allocation failed"); return; }
    pw_properties_setf(p, PW_KEY_LINK_OUTPUT_NODE, "%u", out->node);
    pw_properties_setf(p, PW_KEY_LINK_OUTPUT_PORT, "%u", out->id);
    pw_properties_setf(p, PW_KEY_LINK_INPUT_NODE, "%u", in->node);
    pw_properties_setf(p, PW_KEY_LINK_INPUT_PORT, "%u", in->id);
    l->proxy = pw_core_create_object(d->core, "link-factory", PW_TYPE_INTERFACE_Link, PW_VERSION_LINK, &p->dict, 0);
    pw_properties_free(p);
    if (!l->proxy) { fail(d, "link creation failed"); return; }
    pw_proxy_add_listener(l->proxy, &l->listener, &link_proxy_events, l);
    pw_proxy_add_object_listener(l->proxy, &l->object_listener, &link_events, l);
}
static void command(struct data *d, char *line) {
    if (!strcmp(line, "STOP")) { d->success = true; pw_main_loop_quit(d->main); return; }
    if (!strcmp(line, "START")) {
        if (!d->ready || d->started) { fail(d, "invalid writer activation order"); return; }
        if ((d->probing && pw_filter_set_active(d->probe.filter, true) < 0) ||
            pw_filter_set_active(d->writer.filter, true) < 0) { fail(d, "writer activation failed"); return; }
        d->started = true;
        puts("{\"event\":\"owner_started\"}"); fflush(stdout);
        return;
    }
    char *save = NULL, *token = strtok_r(line, " ", &save);
    uint64_t values[5];
    if (!token || strcmp(token, "LINK")) { fail(d, "unknown native command"); return; }
    for (unsigned i = 0; i < 5; ++i) {
        token = strtok_r(NULL, " ", &save);
        if (!number(token, &values[i])) { fail(d, "invalid link identity"); return; }
    }
    if (strtok_r(NULL, " ", &save)) { fail(d, "trailing link command data"); return; }
    link_command(d, values);
}
static void input_event(void *arg, int fd, uint32_t mask) {
    struct data *d = arg;
    if (mask & (SPA_IO_HUP | SPA_IO_ERR)) { fail(d, "controller input closed"); return; }
    char data[256];
    ssize_t n;
    while ((n = read(fd, data, sizeof(data))) > 0) {
        for (ssize_t i = 0; i < n; ++i) {
            if (data[i] == '\n') {
                d->input[d->input_used] = 0;
                command(d, d->input);
                d->input_used = 0;
                if (failed(d)) return;
            } else if (d->input_used + 1 < sizeof(d->input)) d->input[d->input_used++] = data[i];
            else { fail(d, "control line too long"); return; }
        }
    }
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EINTR)) fail(d, "controller input lost");
}
static void heartbeat(struct data *d) {
    printf("{\"event\":\"owner_progress\",\"writer_frames\":%llu,\"probe_frames\":%llu,\"probe_nonzero\":%llu,\"probe_peak\":%u}\n",
        (unsigned long long)atomic_load(&d->frames), (unsigned long long)atomic_load(&d->probe_frames),
        (unsigned long long)atomic_load(&d->probe_nonzero), atomic_load(&d->probe_peak));
    fflush(stdout);
}
static void timer_event(void *arg, uint64_t count) {
    (void)count;
    struct data *d = arg;
    double t = clock_seconds();
    if (t < 0 || t >= d->deadline) { fail(d, "native owner deadline expired"); return; }
    if (!same_process(d->peer, d->peer_start) || getppid() != d->parent ||
        !same_process(d->parent, d->parent_start)) { fail(d, "server or controller lifetime lost"); return; }
    if (failed(d)) { pw_main_loop_quit(d->main); return; }
    if (t >= d->next_heartbeat) { heartbeat(d); d->next_heartbeat = t + 0.5; }
}
static void core_done(void *arg, uint32_t id, int seq) {
    struct data *d = arg;
    if (id != PW_ID_CORE || seq != d->pending_sync) return;
    d->pending_sync = -1;
    if (!d->ready && d->tx.id != NONE && d->rx.id != NONE && d->writer.id != NONE &&
        (!d->probing || d->probe.id != NONE)) {
        d->ready = true;
        printf("{\"event\":\"owner_ready\",\"pid\":%ld,\"start_ticks\":%llu,\"tx_id\":%u,\"rx_id\":%u,\"writer_id\":%u,\"probe_id\":%u}\n",
            (long)getpid(), (unsigned long long)start_ticks(getpid()), d->tx.id, d->rx.id, d->writer.id, d->probe.id);
        fflush(stdout);
    }
}
static void core_error(void *arg, uint32_t id, int seq, int res, const char *message) {
    (void)id; (void)seq; (void)res; (void)message;
    fail(arg, "private core connection or request failed");
}
static const struct pw_core_events core_events = { PW_VERSION_CORE_EVENTS, .done = core_done, .error = core_error };
static void signal_event(void *arg, int signal_number) { (void)signal_number; fail(arg, "native owner interrupted"); }
static uint16_t le16(const unsigned char *p) { return (uint16_t)p[0] | (uint16_t)p[1] << 8; }
static uint32_t le32(const unsigned char *p) { return (uint32_t)le16(p) | (uint32_t)le16(p + 2) << 16; }
static bool load_wave(struct data *d, const unsigned char *bytes, size_t length) {
    if (length < 44 || memcmp(bytes, "RIFF", 4) || memcmp(bytes + 8, "WAVE", 4) ||
        le32(bytes + 4) != length - 8) return false;
    bool format = false, audio = false;
    for (size_t at = 12; at + 8 <= length;) {
        uint32_t size = le32(bytes + at + 4);
        size_t begin = at + 8;
        if (size > length - begin) return false;
        if (!memcmp(bytes + at, "fmt ", 4)) {
            if (format || size < 16 || le16(bytes + begin) != 1 || le16(bytes + begin + 2) != 1 ||
                le32(bytes + begin + 4) != RATE || le32(bytes + begin + 8) != RATE * 2 ||
                le16(bytes + begin + 12) != 2 || le16(bytes + begin + 14) != 16) return false;
            format = true;
        } else if (!memcmp(bytes + at, "data", 4)) {
            if (audio || size != 576000u * 2u || begin % 2) return false;
            d->samples = (const int16_t *)(bytes + begin); d->sample_count = size / 2; audio = true;
        }
        at = begin + size + (size & 1u);
        if (at > length) return false;
    }
    return format && audio;
}
static int connect_exact(pid_t peer, uint64_t start) {
    if (!same_process(peer, start)) return -1;
    struct stat st;
    if (lstat(REMOTE, &st) < 0 || !S_ISSOCK(st.st_mode) || st.st_uid != geteuid()) return -1;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    memcpy(addr.sun_path, REMOTE, sizeof(REMOTE));
    struct timeval timeout = { .tv_sec = 2 };
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { close(fd); return -1; }
    struct ucred cred; socklen_t size = sizeof(cred);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &size) < 0 || size != sizeof(cred) ||
        cred.pid != peer || cred.uid != geteuid() || !same_process(peer, start)) { close(fd); return -1; }
    return fd;
}
int main(int argc, char **argv) {
    if (argc == 1) {
        puts("{\"mode\":\"inert\",\"native_owner\":true,\"rx\":\"" RX "\"}"); return 0;
    }
    struct data d = { .pending_sync = -1 };
    d.tx.id = d.rx.id = d.writer.id = d.probe.id = NONE;
    uint64_t peer, start, wave_fd;
    if (argc != 7 || strcmp(argv[1], "--serve") || (strcmp(argv[2], "probe") && strcmp(argv[2], "run")) ||
        !number(argv[3], &peer) || !peer || peer > INT_MAX || !number(argv[4], &start) || !start ||
        !number(argv[6], &wave_fd) || wave_fd > INT_MAX || (geteuid() == 0 || getuid() != geteuid())) {
        fputs("Usage: owner --serve probe|run PEER_PID PEER_START DEADLINE_MONOTONIC WAV_FD\n", stderr); return 2;
    }
    char *end;
    errno = 0; d.deadline = strtod(argv[5], &end);
    double now = clock_seconds();
    if (errno || *end || !isfinite(d.deadline) || now < 0 || d.deadline <= now || d.deadline > now + 1800) return 2;
    d.peer = (pid_t)peer; d.peer_start = start; d.probing = !strcmp(argv[2], "probe");
    d.parent = getppid(); d.parent_start = start_ticks(d.parent);
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0 || getppid() != d.parent || !same_process(d.parent, d.parent_start)) return 2;
    alarm((unsigned)ceil(d.deadline - now) + 1);
    struct stat st;
    int wfd = (int)wave_fd;
    if (fstat(wfd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_size < 44 || st.st_size > 4 * 1024 * 1024 ||
        (fcntl(wfd, F_GETFL) & O_ACCMODE) != O_RDONLY) return 2;
    size_t length = (size_t)st.st_size;
    void *mapping = mmap(NULL, length, PROT_READ, MAP_PRIVATE, wfd, 0);
    close(wfd);
    if (mapping == MAP_FAILED) return 2;
    if (!load_wave(&d, mapping, length)) { munmap(mapping, length); return 2; }
    int fd = connect_exact(d.peer, d.peer_start);
    if (fd < 0) { munmap(mapping, length); return 2; }
    pw_init(NULL, NULL);
    d.main = pw_main_loop_new(NULL);
    if (!d.main) goto cleanup;
    d.loop = pw_main_loop_get_loop(d.main);
    d.error_event = pw_loop_add_event(d.loop, error_event, &d);
    d.timer = pw_loop_add_timer(d.loop, timer_event, &d);
    int flags = fcntl(STDIN_FILENO, F_GETFL);
    if (flags < 0 || fcntl(STDIN_FILENO, F_SETFL, flags | O_NONBLOCK) < 0) goto cleanup;
    d.control = pw_loop_add_io(d.loop, STDIN_FILENO, SPA_IO_IN | SPA_IO_HUP | SPA_IO_ERR, false, input_event, &d);
    d.context = pw_context_new(d.loop, pw_properties_new("config.name", CONFIG, "core.daemon", "false",
        "support.dbus", "false", NULL), 0);
    if (!d.context || !d.timer || !d.control || !d.error_event) goto cleanup;
    d.core = pw_context_connect_fd(d.context, fd, pw_properties_new(PW_KEY_APP_NAME, "Rina bounded native owner", NULL), 0);
    fd = -1;
    if (!d.core) goto cleanup;
    pw_core_add_listener(d.core, &d.core_listener, &core_events, &d);
    d.registry = pw_core_get_registry(d.core, PW_VERSION_REGISTRY, 0);
    if (!d.registry) goto cleanup;
    pw_registry_add_listener(d.registry, &d.registry_listener, &registry_events, &d);
    if (!make_adapter(&d, &d.tx, true) || !make_adapter(&d, &d.rx, false) ||
        !make_filter(&d, &d.writer, false) || (d.probing && !make_filter(&d, &d.probe, true))) goto cleanup;
    pw_loop_add_signal(d.loop, SIGINT, signal_event, &d);
    pw_loop_add_signal(d.loop, SIGTERM, signal_event, &d);
    struct timespec interval = { .tv_nsec = 100000000 };
    pw_loop_update_timer(d.loop, d.timer, &interval, &interval, false);
    sync_core(&d);
    pw_main_loop_run(d.main);
cleanup:
    d.stopping = true;
    if (d.writer.filter) pw_filter_set_active(d.writer.filter, false);
    if (d.probe.filter) pw_filter_set_active(d.probe.filter, false);
    heartbeat(&d);
    for (unsigned i = 0; i < MAX_LINKS; ++i) if (d.links[i].proxy) pw_proxy_destroy(d.links[i].proxy);
    if (d.writer.filter) pw_filter_destroy(d.writer.filter);
    if (d.probe.filter) pw_filter_destroy(d.probe.filter);
    if (d.tx.proxy) pw_proxy_destroy(d.tx.proxy);
    if (d.rx.proxy) pw_proxy_destroy(d.rx.proxy);
    if (d.registry) pw_proxy_destroy((struct pw_proxy *)d.registry);
    if (d.core) pw_core_disconnect(d.core);
    if (d.context) pw_context_destroy(d.context);
    if (d.main) pw_main_loop_destroy(d.main);
    if (fd >= 0) close(fd);
    munmap(mapping, length);
    alarm(0);
    pw_deinit();
    bool ok = d.success && !failed(&d);
    fprintf(stdout, "{\"event\":\"owner_exit\",\"ok\":%s}\n", ok ? "true" : "false");
    if (!ok) fprintf(stderr, "native owner: %s\n", atomic_load(&d.failure) ? atomic_load(&d.failure) : "incomplete initialization");
    return ok ? 0 : 1;
}
