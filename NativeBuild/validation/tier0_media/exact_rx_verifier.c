#define _GNU_SOURCE
/* v9: retain verified node and port state across parameter-only updates. */
/* Controlled RX-monitor verifier. Default invocation is inert.
 * No Pulse client, default source, autoconnection, reconnect, or source search.
 * Parent review/build/validation is required before --record or --control use.
 */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <pipewire/pipewire.h>
#include <pipewire/filter.h>

#define RX_NAME "tier0.synthetic.rx"
#define VERIFIER_NAME "tier0.synthetic.verifier"
#define ROOT "/run/tier0-media/state"
#define RATE 48000u
#define MAX_PORTS 256u
#define MAX_LINKS 512u
#define NONE SPA_ID_INVALID

struct config {
    const char *remote;
    pid_t peer_pid, owner_pid;
    uint64_t peer_start, owner_start, node_serial;
    uint32_t node_id, client_id, seconds;
};
struct data;
struct port_record {
    bool live, input, monitor;
    uint32_t id, node;
    uint64_t serial;
    int channel;
};
struct link_record { bool live; uint32_t id, input, output; };
struct port_watch {
    struct data *d;
    struct port_record pin;
    struct pw_port *proxy;
    struct spa_hook listener;
    bool info_ok;
};
struct link_watch {
    struct data *d;
    unsigned channel;
    struct pw_proxy *proxy;
    struct spa_hook proxy_listener, object_listener;
    uint32_t id;
    enum pw_link_state state;
};
struct filter_port { struct data *d; unsigned channel; };
enum stage { DISCOVER, LINKING, NEGOTIATING, ARMING, ACTIVE, FINALIZING, FINISHED };
struct data {
    struct config c;
    struct pw_main_loop *main;
    struct pw_loop *loop;
    struct pw_context *context;
    struct pw_core *core;
    struct pw_registry *registry;
    struct pw_filter *filter;
    struct pw_node *target;
    struct pw_node *self_node;
    struct pw_client *owner;
    struct spa_hook core_listener, registry_listener, filter_listener;
    struct spa_hook target_listener, owner_listener;
    struct spa_hook self_listener;
    struct spa_source *control, *timer;
    struct port_record ports[MAX_PORTS];
    struct link_record links[MAX_LINKS];
    struct port_watch rx[2], input[2];
    struct link_watch owned_links[2];
    struct filter_port *input_data[2];
    uint32_t self_id, self_registry_id;
    uint64_t self_registry_serial;
    bool self_announced;
    uint32_t self_inputs, self_outputs;
    bool self_inputs_known, self_outputs_known, self_policy_known;
    int pending_sync;
    bool target_ok, owner_ok, self_ok, cleaning, success;
    enum stage stage;
    _Atomic bool armed, full;
    _Atomic(const char *) failure;
    int16_t *pcm;
    size_t capacity;
    _Atomic size_t frames;
    double launch_time, capture_deadline;
};

static double now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0) return -1;
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1000000000.0;
}
static bool number(const char *text, uint64_t *out) {
    if (!text || !*text || *text == '-' || *text == '+') return false;
    for (const char *p = text; *p; ++p) if (*p < '0' || *p > '9') return false;
    errno = 0;
    char *end;
    unsigned long long value = strtoull(text, &end, 10);
    if (errno || *end) return false;
    *out = value;
    return true;
}
static bool dict_u64(const struct spa_dict *p, const char *key, uint64_t expected) {
    uint64_t value;
    return p && number(spa_dict_lookup(p, key), &value) && value == expected;
}
static bool dict_text(const struct spa_dict *p, const char *key, const char *expected) {
    const char *value = p ? spa_dict_lookup(p, key) : NULL;
    return value && strcmp(value, expected) == 0;
}
static uint64_t process_start(pid_t pid) {
    char path[64], buf[4096];
    snprintf(path, sizeof(path), "/proc/%ld/stat", (long)pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0 || (size_t)n == sizeof(buf) - 1) return 0;
    buf[n] = 0;
    char *tail = strrchr(buf, ')'), *save = NULL;
    if (!tail || tail[1] != ' ') return 0;
    char *token = strtok_r(tail + 2, " ", &save);
    for (unsigned i = 0; token && i < 19; ++i) token = strtok_r(NULL, " ", &save);
    uint64_t value;
    return number(token, &value) ? value : 0;
}
static bool process_same_user(pid_t pid, uint64_t start) {
    if (!start || process_start(pid) != start) return false;
    char path[64], buffer[4096];
    snprintf(path, sizeof(path), "/proc/%ld/status", (long)pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return false;
    ssize_t size = read(fd, buffer, sizeof(buffer) - 1);
    close(fd);
    if (size <= 0 || (size_t)size == sizeof(buffer) - 1) return false;
    buffer[size] = 0;
    char *line = strstr(buffer, "\nUid:");
    if (line) ++line;
    else if (!strncmp(buffer, "Uid:", 4)) line = buffer;
    if (!line) return false;
    unsigned a, b, c, e;
    uid_t uid = geteuid();
    return sscanf(line, "Uid:%u%u%u%u", &a, &b, &c, &e) == 4 &&
           a == uid && b == uid && c == uid && e == uid && process_start(pid) == start;
}
static void fail(struct data *d, const char *message) {
    const char *unset = NULL;
    atomic_compare_exchange_strong(&d->failure, &unset, message);
    atomic_store_explicit(&d->armed, false, memory_order_release);
    if (d->control) pw_loop_signal_event(d->loop, d->control);
}
static bool failed(struct data *d) { return atomic_load(&d->failure) != NULL; }
static void schedule_sync(struct data *d) {
    if (!d->cleaning && !failed(d) && d->pending_sync < 0)
        d->pending_sync = pw_core_sync(d->core, PW_ID_CORE, 0);
    if (d->pending_sync < 0 && !d->cleaning && !failed(d)) fail(d, "native synchronization failed");
}
static struct port_record *find_port(struct data *d, uint32_t id) {
    for (unsigned i = 0; i < MAX_PORTS; ++i)
        if (d->ports[i].live && d->ports[i].id == id) return &d->ports[i];
    return NULL;
}
static bool parse_port(uint32_t id, const struct spa_dict *p, struct port_record *out) {
    uint64_t node, serial;
    const char *direction = p ? spa_dict_lookup(p, PW_KEY_PORT_DIRECTION) : NULL;
    if (!p || !number(spa_dict_lookup(p, PW_KEY_NODE_ID), &node) || node > UINT32_MAX ||
        !number(spa_dict_lookup(p, PW_KEY_OBJECT_SERIAL), &serial) || !serial ||
        !direction || (strcmp(direction, "in") && strcmp(direction, "out"))) return false;
    const char *monitor = spa_dict_lookup(p, PW_KEY_PORT_MONITOR);
    const char *channel = spa_dict_lookup(p, "audio.channel");
    if (monitor && strcmp(monitor, "true") && strcmp(monitor, "false")) return false;
    *out = (struct port_record){ .live = true, .id = id, .node = (uint32_t)node,
        .serial = serial, .input = !strcmp(direction, "in"),
        .monitor = monitor && !strcmp(monitor, "true"),
        .channel = channel && !strcmp(channel, "FL") ? 0 : channel && !strcmp(channel, "FR") ? 1 : -1 };
    return true;
}
static bool same_port(const struct port_record *a, const struct port_record *b) {
    return a->id == b->id && a->node == b->node && a->serial == b->serial &&
           a->input == b->input && a->monitor == b->monitor && a->channel == b->channel;
}
static void port_info(void *userdata, const struct pw_port_info *info) {
    struct port_watch *w = userdata;
    if (w->d->cleaning) return;
    const struct port_record *registered = find_port(w->d, w->pin.id);
    if (!registered || !same_port(registered, &w->pin) || info->id != w->pin.id ||
        info->direction != (w->pin.input ? PW_DIRECTION_INPUT : PW_DIRECTION_OUTPUT)) {
        fail(w->d, "pinned port identity or direction changed"); return;
    }
    /* PARAMS-only events may carry an empty property dictionary. They cannot
     * establish initial identity or erase the already validated property proof. */
    if (!(info->change_mask & PW_PORT_CHANGE_MASK_PROPS)) {
        schedule_sync(w->d);
        return;
    }
    struct port_record current;
    if (!info->props || !parse_port(w->pin.id, info->props, &current) ||
        !same_port(&current, &w->pin)) {
        fail(w->d, "pinned monitor or receiver port changed"); return;
    }
    w->info_ok = true;
    schedule_sync(w->d);
}
static const struct pw_port_events port_events = { PW_VERSION_PORT_EVENTS, .info = port_info };
static void target_info(void *userdata, const struct pw_node_info *info) {
    struct data *d = userdata;
    if (d->cleaning || !(info->change_mask & PW_NODE_CHANGE_MASK_PROPS)) return;
    if (!info->props) { fail(d, "owned RX property proof was cleared"); return; }
    const struct spa_dict *p = info->props;
    if (!dict_u64(p, PW_KEY_OBJECT_SERIAL, d->c.node_serial) ||
        !dict_u64(p, PW_KEY_CLIENT_ID, d->c.client_id) ||
        !dict_text(p, PW_KEY_NODE_NAME, RX_NAME) ||
        !dict_text(p, PW_KEY_MEDIA_CLASS, "Audio/Sink") ||
        !dict_text(p, PW_KEY_FACTORY_NAME, "support.null-audio-sink")) {
        fail(d, "owned RX node identity or null-sink factory changed");
        return;
    }
    d->target_ok = true;
    schedule_sync(d);
}
static const struct pw_node_events node_events = { PW_VERSION_NODE_EVENTS, .info = target_info };
static void owner_info(void *userdata, const struct pw_client_info *info) {
    struct data *d = userdata;
    if (d->cleaning || !info->props) return;
    const struct spa_dict *p = info->props;
    const char *claim = spa_dict_lookup(p, PW_KEY_APP_PROCESS_ID);
    const char *api = spa_dict_lookup(p, PW_KEY_CLIENT_API);
    uint64_t claim_pid;
    if (!dict_u64(p, "pipewire.sec.pid", d->c.owner_pid) ||
        !dict_u64(p, "pipewire.sec.uid", geteuid()) ||
        (api && !strcmp(api, "pipewire-pulse")) ||
        (claim && (!number(claim, &claim_pid) || claim_pid != (uint64_t)d->c.owner_pid)) ||
        !process_same_user(d->c.owner_pid, d->c.owner_start)) {
        fail(d, "RX owner lacks exact authenticated native identity");
        return;
    }
    d->owner_ok = true;
    schedule_sync(d);
}
static const struct pw_client_events client_events = { PW_VERSION_CLIENT_EVENTS, .info = owner_info };
static bool validate_links(struct data *d, bool require_owned) {
    unsigned counts[2] = {0, 0};
    for (unsigned i = 0; i < MAX_LINKS; ++i) {
        struct link_record *l = &d->links[i];
        if (!l->live) continue;
        for (unsigned c = 0; c < 2; ++c) {
            if (l->output == d->input[c].pin.id) { fail(d, "receiver input used as an output"); return false; }
            if (l->input != d->input[c].pin.id) continue;
            struct port_record *output = find_port(d, l->output);
            struct port_record *input = find_port(d, l->input);
            if (!output || !input || !same_port(output, &d->rx[c].pin) ||
                !same_port(input, &d->input[c].pin) || output->input || !output->monitor ||
                !input->input || input->monitor || ++counts[c] > 1 ||
                (require_owned && l->id != d->owned_links[c].id)) {
                fail(d, "receiver has an unexpected or ambiguous input link"); return false;
            }
        }
    }
    if (require_owned && (counts[0] != 1 || counts[1] != 1)) {
        fail(d, "exact owned monitor link was lost"); return false;
    }
    return true;
}
static void link_bound(void *userdata, uint32_t id) {
    struct link_watch *w = userdata;
    if (w->id != NONE && w->id != id) { fail(w->d, "owned link identity changed"); return; }
    w->id = id;
    schedule_sync(w->d);
}
static void link_removed(void *userdata) {
    struct link_watch *w = userdata;
    if (!w->d->cleaning) fail(w->d, "owned monitor link was removed");
}
static void link_error(void *userdata, int seq, int res, const char *message) {
    (void)seq; (void)res; (void)message;
    struct link_watch *w = userdata;
    if (!w->d->cleaning) fail(w->d, "owned monitor link failed");
}
static const struct pw_proxy_events link_proxy_events = {
    PW_VERSION_PROXY_EVENTS, .bound = link_bound, .removed = link_removed, .error = link_error
};
static void link_info(void *userdata, const struct pw_link_info *info) {
    struct link_watch *w = userdata;
    w->state = info->state;
    if (info->state == PW_LINK_STATE_ERROR || info->state == PW_LINK_STATE_UNLINKED)
        fail(w->d, "owned monitor link is not usable");
    else schedule_sync(w->d);
}
static const struct pw_link_events link_events = { PW_VERSION_LINK_EVENTS, .info = link_info };
static bool select_and_watch_ports(struct data *d) {
    for (unsigned c = 0; c < 2; ++c) {
        struct port_record *rx = NULL, *input = NULL;
        for (unsigned i = 0; i < MAX_PORTS; ++i) {
            struct port_record *p = &d->ports[i];
            if (!p->live || p->channel != (int)c) continue;
            if (p->node == d->c.node_id && !p->input && p->monitor) {
                if (rx) { fail(d, "ambiguous RX monitor channel"); return false; }
                rx = p;
            }
            if (p->node == d->self_id && p->input && !p->monitor) {
                if (input) { fail(d, "ambiguous receiver input channel"); return false; }
                input = p;
            }
        }
        if (!rx || !input) return false;
        struct port_watch *watch[2] = { &d->rx[c], &d->input[c] };
        struct port_record *records[2] = { rx, input };
        for (unsigned j = 0; j < 2; ++j) {
            struct port_watch *w = watch[j];
            if (w->proxy && !same_port(&w->pin, records[j])) { fail(d, "selected port was replaced"); return false; }
            if (!w->proxy) {
                w->d = d; w->pin = *records[j];
                w->proxy = pw_registry_bind(d->registry, w->pin.id, PW_TYPE_INTERFACE_Port, PW_VERSION_PORT, 0);
                if (!w->proxy) { fail(d, "cannot bind exact monitor or input port"); return false; }
                pw_port_add_listener(w->proxy, &w->listener, &port_events, w);
            }
        }
    }
    return d->rx[0].info_ok && d->rx[1].info_ok && d->input[0].info_ok && d->input[1].info_ok;
}
static bool pinned_endpoints_valid(struct data *d) {
    if (!d->target_ok || !d->owner_ok || !d->self_ok) {
        fail(d, "pinned endpoint policy proof is incomplete"); return false;
    }
    for (unsigned c = 0; c < 2; ++c) {
        struct port_record *rx = find_port(d, d->rx[c].pin.id);
        struct port_record *input = find_port(d, d->input[c].pin.id);
        if (!d->rx[c].info_ok || !d->input[c].info_ok || !rx || !input ||
            !same_port(rx, &d->rx[c].pin) || !same_port(input, &d->input[c].pin)) {
            fail(d, "pinned monitor or receiver port proof was lost"); return false;
        }
    }
    return validate_links(d, true);
}
static bool fresh_sync(struct data *d, const char *error) {
    if (d->cleaning || failed(d)) return false;
    d->pending_sync = pw_core_sync(d->core, PW_ID_CORE, 0);
    if (d->pending_sync < 0) { fail(d, error); return false; }
    return true;
}
static void bind_receiver_node(struct data *d);
static void drive(struct data *d) {
    if (d->cleaning || failed(d)) return;
    if (!process_same_user(d->c.owner_pid, d->c.owner_start) ||
        !process_same_user(d->c.peer_pid, d->c.peer_start)) {
        fail(d, "pinned server or RX owner disappeared or was replaced"); return;
    }
    if (d->stage == DISCOVER) {
        if (!d->self_node) {
            bind_receiver_node(d);
            return;
        }
        if (!d->target_ok || !d->owner_ok || !d->self_ok || d->self_id == NONE || !select_and_watch_ports(d)) return;
        if (!validate_links(d, false)) return;
        for (unsigned i = 0; i < MAX_LINKS; ++i)
            if (d->links[i].live && (d->links[i].input == d->input[0].pin.id || d->links[i].input == d->input[1].pin.id)) {
                fail(d, "receiver was linked before explicit owned link creation"); return;
            }
        d->stage = LINKING;
        for (unsigned c = 0; c < 2; ++c) {
            struct pw_properties *p = pw_properties_new(PW_KEY_OBJECT_LINGER, "false", NULL);
            if (!p) { fail(d, "cannot allocate owned link properties"); return; }
            pw_properties_setf(p, PW_KEY_LINK_OUTPUT_PORT, "%u", d->rx[c].pin.id);
            pw_properties_setf(p, PW_KEY_LINK_INPUT_PORT, "%u", d->input[c].pin.id);
            struct link_watch *w = &d->owned_links[c];
            w->d = d; w->channel = c; w->id = NONE; w->state = PW_LINK_STATE_INIT;
            w->proxy = pw_core_create_object(d->core, "link-factory", PW_TYPE_INTERFACE_Link, PW_VERSION_LINK, &p->dict, 0);
            pw_properties_free(p);
            if (!w->proxy) { fail(d, "cannot create exact monitor link"); return; }
            pw_proxy_add_listener(w->proxy, &w->proxy_listener, &link_proxy_events, w);
            pw_proxy_add_object_listener(w->proxy, &w->object_listener, &link_events, w);
        }
        schedule_sync(d);
    } else if (d->stage == LINKING) {
        for (unsigned c = 0; c < 2; ++c)
            if (d->owned_links[c].id == NONE) return;
        if (!pinned_endpoints_valid(d)) return;
        /* Inactive endpoints cannot negotiate. Activate only the verified links,
         * but leave process_audio() unable to read or retain samples. */
        atomic_store_explicit(&d->armed, false, memory_order_release);
        d->stage = NEGOTIATING;
        if (pw_filter_set_active(d->filter, true) < 0) {
            fail(d, "cannot activate verified links for negotiation"); return;
        }
        fresh_sync(d, "cannot confirm negotiation activation");
    } else if (d->stage == NEGOTIATING) {
        if (!pinned_endpoints_valid(d)) return;
        for (unsigned c = 0; c < 2; ++c)
            if (d->owned_links[c].state != PW_LINK_STATE_PAUSED &&
                d->owned_links[c].state != PW_LINK_STATE_ACTIVE) return;
        d->stage = ARMING;
        /* A new barrier after negotiation must complete before sample arming. */
        fresh_sync(d, "cannot establish post-negotiation identity barrier");
    } else if (d->stage == ARMING) {
        if (!pinned_endpoints_valid(d)) return;
        for (unsigned c = 0; c < 2; ++c)
            if (d->owned_links[c].state != PW_LINK_STATE_PAUSED &&
                d->owned_links[c].state != PW_LINK_STATE_ACTIVE) {
                fail(d, "owned link lost negotiation before sample arming"); return;
            }
        d->capture_deadline = now() + d->c.seconds;
        d->stage = ACTIVE;
        atomic_store_explicit(&d->armed, true, memory_order_release);
        printf("TIER0_RX_MONITOR_ARMED {\"pid\":%ld,\"node_id\":%u,\"node_serial\":%llu,\"monitor_ports\":[%u,%u],\"links\":[%u,%u],\"peer_reception_claimed\":false}\n",
               (long)getpid(), d->c.node_id, (unsigned long long)d->c.node_serial,
               d->rx[0].pin.id, d->rx[1].pin.id, d->owned_links[0].id, d->owned_links[1].id);
        fflush(stdout);
    } else if (d->stage == ACTIVE) {
        pinned_endpoints_valid(d);
    } else if (d->stage == FINALIZING) {
        if (!pinned_endpoints_valid(d)) return;
        d->success = d->frames > 0;
        if (!d->success) { fail(d, "exact monitor produced no samples"); return; }
        d->stage = FINISHED;
        pw_main_loop_quit(d->main);
    }
}
static void core_done(void *userdata, uint32_t id, int seq) {
    struct data *d = userdata;
    if (id == PW_ID_CORE && seq == d->pending_sync) { d->pending_sync = -1; drive(d); }
}
static void core_error(void *userdata, uint32_t id, int seq, int res, const char *message) {
    fprintf(stderr, "RX native server error: id=%u seq=%d res=%d message=%.240s\n",
            id, seq, res, message ? message : "");
    fail(userdata, "native server connection or object request failed");
}
static const struct pw_core_events core_events = { PW_VERSION_CORE_EVENTS, .done = core_done, .error = core_error };
static void registry_global(void *userdata, uint32_t id, uint32_t permissions, const char *type, uint32_t version, const struct spa_dict *p) {
    (void)permissions; (void)version;
    struct data *d = userdata;
    if (d->cleaning || failed(d)) return;
    if (!strcmp(type, PW_TYPE_INTERFACE_Node) && id == d->c.node_id) {
        if (d->target || !dict_u64(p, PW_KEY_OBJECT_SERIAL, d->c.node_serial) ||
            !dict_u64(p, PW_KEY_CLIENT_ID, d->c.client_id) || !dict_text(p, PW_KEY_NODE_NAME, RX_NAME) ||
            !dict_text(p, PW_KEY_MEDIA_CLASS, "Audio/Sink")) { fail(d, "RX node was missing, replaced, or ambiguous"); return; }
        d->target = pw_registry_bind(d->registry, id, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
        if (!d->target) { fail(d, "cannot bind pinned RX node"); return; }
        pw_node_add_listener(d->target, &d->target_listener, &node_events, d);
    } else if (!strcmp(type, PW_TYPE_INTERFACE_Node) &&
               (id == d->self_id || (p && dict_text(p, PW_KEY_NODE_NAME, VERIFIER_NAME)))) {
        uint64_t serial;
        if (!p || !number(spa_dict_lookup(p, PW_KEY_OBJECT_SERIAL), &serial) || !serial ||
            !dict_text(p, PW_KEY_NODE_NAME, VERIFIER_NAME) ||
            !dict_text(p, PW_KEY_MEDIA_CLASS, "Stream/Input/Audio") ||
            (d->self_id != NONE && id != d->self_id) ||
            (d->self_announced && (id != d->self_registry_id || serial != d->self_registry_serial))) {
            fail(d, "receiver registry identity changed or is ambiguous"); return;
        }
        d->self_registry_id = id;
        d->self_registry_serial = serial;
        d->self_announced = true;
        fresh_sync(d, "cannot confirm receiver registry announcement");
    } else if (!strcmp(type, PW_TYPE_INTERFACE_Client) && id == d->c.client_id) {
        if (d->owner) { fail(d, "RX owner client was replaced"); return; }
        d->owner = pw_registry_bind(d->registry, id, PW_TYPE_INTERFACE_Client, PW_VERSION_CLIENT, 0);
        if (!d->owner) { fail(d, "cannot bind RX owner client"); return; }
        pw_client_add_listener(d->owner, &d->owner_listener, &client_events, d);
    } else if (!strcmp(type, PW_TYPE_INTERFACE_Port)) {
        struct port_record record;
        if (!parse_port(id, p, &record)) { fail(d, "port identity metadata is incomplete"); return; }
        unsigned slot;
        for (slot = 0; slot < MAX_PORTS && d->ports[slot].live; ++slot) {}
        if (slot == MAX_PORTS) { fail(d, "bounded port registry capacity exceeded"); return; }
        d->ports[slot] = record;
    } else if (!strcmp(type, PW_TYPE_INTERFACE_Link)) {
        uint64_t input, output;
        if (!p || !number(spa_dict_lookup(p, PW_KEY_LINK_INPUT_PORT), &input) || input > UINT32_MAX ||
            !number(spa_dict_lookup(p, PW_KEY_LINK_OUTPUT_PORT), &output) || output > UINT32_MAX) {
            fail(d, "link endpoint metadata is incomplete"); return;
        }
        unsigned slot;
        for (slot = 0; slot < MAX_LINKS && d->links[slot].live; ++slot) {}
        if (slot == MAX_LINKS) { fail(d, "bounded link registry capacity exceeded"); return; }
        d->links[slot] = (struct link_record){ true, id, (uint32_t)input, (uint32_t)output };
        if (d->stage >= NEGOTIATING && d->stage <= FINALIZING) validate_links(d, true);
    }
    schedule_sync(d);
}
static void registry_remove(void *userdata, uint32_t id) {
    struct data *d = userdata;
    if (d->cleaning) return;
    if (id == d->c.node_id || id == d->c.client_id || id == d->self_id)
        fail(d, "pinned RX, owner, or receiver disappeared");
    for (unsigned c = 0; c < 2; ++c)
        if ((d->rx[c].proxy && id == d->rx[c].pin.id) ||
            (d->input[c].proxy && id == d->input[c].pin.id) ||
            (d->owned_links[c].id != NONE && id == d->owned_links[c].id))
            fail(d, "pinned monitor port or owned link disappeared");
    for (unsigned i = 0; i < MAX_PORTS; ++i) if (d->ports[i].live && d->ports[i].id == id) d->ports[i].live = false;
    for (unsigned i = 0; i < MAX_LINKS; ++i) if (d->links[i].live && d->links[i].id == id) d->links[i].live = false;
    schedule_sync(d);
}
static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS, .global = registry_global, .global_remove = registry_remove
};
static void self_info(void *userdata, const struct pw_node_info *info) {
    struct data *d = userdata;
    if (d->cleaning) return;
    if (!d->self_announced || info->id != d->self_id) {
        fail(d, "receiver info no longer matches its pinned identity"); return;
    }
    if (info->change_mask & PW_NODE_CHANGE_MASK_PROPS) {
        const struct spa_dict *p = info->props;
        if (!p || !dict_u64(p, PW_KEY_OBJECT_SERIAL, d->self_registry_serial) ||
            !dict_text(p, PW_KEY_NODE_NAME, VERIFIER_NAME) ||
            !dict_text(p, PW_KEY_MEDIA_CLASS, "Stream/Input/Audio") ||
            !dict_text(p, PW_KEY_NODE_AUTOCONNECT, "false") ||
            !dict_text(p, PW_KEY_NODE_DONT_RECONNECT, "true") ||
            !dict_text(p, "node.dont-fallback", "true")) {
            fail(d, "actual receiver policy changed"); return;
        }
        d->self_policy_known = true;
    }
    if (info->change_mask & PW_NODE_CHANGE_MASK_INPUT_PORTS) {
        d->self_inputs = info->n_input_ports; d->self_inputs_known = true;
    }
    if (info->change_mask & PW_NODE_CHANGE_MASK_OUTPUT_PORTS) {
        d->self_outputs = info->n_output_ports; d->self_outputs_known = true;
    }
    if ((d->self_outputs_known && d->self_outputs != 0) ||
        (d->self_inputs_known && d->self_inputs > 2) ||
        (d->stage >= NEGOTIATING && (!d->self_inputs_known || !d->self_outputs_known ||
                                   d->self_inputs != 2 || d->self_outputs != 0))) {
        fail(d, "actual receiver port layout changed"); return;
    }
    d->self_ok = d->self_policy_known && d->self_inputs_known && d->self_outputs_known &&
                 d->self_inputs == 2 && d->self_outputs == 0;
    schedule_sync(d);
}
static const struct pw_node_events self_events = { PW_VERSION_NODE_EVENTS, .info = self_info };
static void bind_receiver_node(struct data *d) {
    if (d->self_id == NONE || !d->self_announced) return;
    if (d->self_id != d->self_registry_id) {
        fail(d, "bound receiver does not match its registry announcement"); return;
    }
    d->self_node = pw_registry_bind(d->registry, d->self_id, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
    if (!d->self_node) { fail(d, "cannot verify announced receiver policy"); return; }
    pw_node_add_listener(d->self_node, &d->self_listener, &self_events, d);
}
static void filter_state(void *userdata, enum pw_filter_state old, enum pw_filter_state state, const char *error) {
    (void)old; (void)error;
    struct data *d = userdata;
    if (d->cleaning) return;
    if (state == PW_FILTER_STATE_ERROR || (state == PW_FILTER_STATE_UNCONNECTED && d->self_id != NONE))
        fail(d, "native receiver disconnected");
    if (state == PW_FILTER_STATE_PAUSED || state == PW_FILTER_STATE_STREAMING) {
        uint32_t id = pw_filter_get_node_id(d->filter);
        if (d->self_id != NONE && d->self_id != id) { fail(d, "receiver identity changed"); return; }
        if (id == NONE || (d->self_announced && id != d->self_registry_id)) {
            fail(d, "receiver bound identity does not match registry"); return;
        }
        d->self_id = id;
        schedule_sync(d);
    }
}
static void process_audio(void *userdata, struct spa_io_position *position) {
    struct data *d = userdata;
    if (!atomic_load_explicit(&d->armed, memory_order_acquire)) return;
    if (position->clock.rate.num != 1 || position->clock.rate.denom != RATE) { fail(d, "unexpected monitor processing rate"); return; }
    if (position->clock.duration > UINT32_MAX) { fail(d, "invalid monitor buffer duration"); return; }
    uint32_t count = (uint32_t)position->clock.duration;
    float *left = pw_filter_get_dsp_buffer(d->input_data[0], count);
    float *right = pw_filter_get_dsp_buffer(d->input_data[1], count);
    if (!left || !right) { fail(d, "missing exact monitor channel buffer"); return; }
    size_t frames = atomic_load_explicit(&d->frames, memory_order_relaxed);
    size_t remaining = d->capacity - frames;
    size_t take = count < remaining ? count : remaining;
    for (size_t i = 0; i < take; ++i) {
        if (!isfinite(left[i]) || !isfinite(right[i])) { fail(d, "non-finite monitor sample"); return; }
        float l = fminf(1.0f, fmaxf(-1.0f, left[i]));
        float r = fminf(1.0f, fmaxf(-1.0f, right[i]));
        d->pcm[(frames + i) * 2] = (int16_t)lrintf(l * 32767.0f);
        d->pcm[(frames + i) * 2 + 1] = (int16_t)lrintf(r * 32767.0f);
    }
    frames += take;
    atomic_store_explicit(&d->frames, frames, memory_order_release);
    if (frames == d->capacity) {
        atomic_store_explicit(&d->armed, false, memory_order_release);
        atomic_store(&d->full, true);
        pw_loop_signal_event(d->loop, d->control);
    }
}
static const struct pw_filter_events filter_events = {
    PW_VERSION_FILTER_EVENTS, .state_changed = filter_state, .process = process_audio
};
static void control_event(void *userdata, uint64_t count) {
    (void)count;
    struct data *d = userdata;
    if (failed(d)) {
        if (d->filter) pw_filter_set_active(d->filter, false);
        pw_main_loop_quit(d->main);
    } else if (d->stage == ACTIVE && atomic_load(&d->full)) {
        atomic_store_explicit(&d->armed, false, memory_order_release);
        d->stage = FINALIZING;
        if (pw_filter_set_active(d->filter, false) < 0) { fail(d, "cannot stop monitor receiver"); return; }
        /* This barrier must follow deactivation, not reuse an earlier pending sync. */
        fresh_sync(d, "cannot confirm monitor deactivation");
    }
}
static void timer_event(void *userdata, uint64_t count) {
    (void)count;
    struct data *d = userdata;
    double t = now();
    if (t < 0 || t - d->launch_time > d->c.seconds + 8.0) { fail(d, "bounded verifier lifetime expired"); return; }
    if (!process_same_user(d->c.owner_pid, d->c.owner_start) ||
        !process_same_user(d->c.peer_pid, d->c.peer_start)) { fail(d, "pinned process identity disappeared"); return; }
    if (d->stage < ACTIVE && t - d->launch_time > 5.0) {
        fail(d, "exact monitor proof was not ready within startup deadline"); return;
    }
    if (d->stage == ACTIVE && t >= d->capture_deadline) {
        atomic_store(&d->full, true);
        control_event(d, 1);
    }
}
static void signal_event(void *userdata, int number) { (void)number; fail(userdata, "verifier interrupted; samples discarded"); }
static void put16(unsigned char *p, uint16_t v) { p[0] = v; p[1] = v >> 8; }
static void put32(unsigned char *p, uint32_t v) { for (unsigned i = 0; i < 4; ++i) p[i] = v >> (8 * i); }
static bool save_capture(struct data *d) {
#if __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error This verifier requires the explicitly scoped x86-64 little-endian client.
#endif
    size_t frames = atomic_load_explicit(&d->frames, memory_order_acquire);
    char directory[] = ROOT "/rx-verifier-XXXXXX";
    if (!mkdtemp(directory)) return false;
    char path[PATH_MAX];
    if (snprintf(path, sizeof(path), "%s/capture.wav", directory) >= (int)sizeof(path)) return false;
    int fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return false;
    uint32_t bytes = (uint32_t)(frames * 4);
    unsigned char header[44] = {0};
    memcpy(header, "RIFF", 4); put32(header + 4, bytes + 36); memcpy(header + 8, "WAVEfmt ", 8);
    put32(header + 16, 16); put16(header + 20, 1); put16(header + 22, 2);
    put32(header + 24, RATE); put32(header + 28, RATE * 4); put16(header + 32, 4); put16(header + 34, 16);
    memcpy(header + 36, "data", 4); put32(header + 40, bytes);
    const unsigned char *parts[2] = { header, (const unsigned char *)d->pcm };
    size_t sizes[2] = { sizeof(header), bytes };
    bool ok = true;
    for (unsigned part = 0; part < 2 && ok; ++part) {
        size_t offset = 0;
        while (offset < sizes[part]) {
            ssize_t n = write(fd, parts[part] + offset, sizes[part] - offset);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { ok = false; break; }
            offset += (size_t)n;
        }
    }
    if (close(fd) < 0) ok = false;
    if (!ok) { unlink(path); return false; }
    printf("TIER0_RX_CAPTURE_COMPLETE {\"path\":\"%s\",\"frames\":%zu,\"rate\":%u,\"channels\":2,\"peer_reception_claimed\":false}\n", path, frames, RATE);
    return true;
}
static bool config_from(char **args, struct config *c) {
    uint64_t value[8];
    for (unsigned i = 0; i < 8; ++i) if (!number(args[i + 1], &value[i])) return false;
    if (!args[0] || strcmp(args[0], "/run/tier0-media/pw/tier0-pw") || strlen(args[0]) >= sizeof(((struct sockaddr_un *)0)->sun_path) ||
        !value[0] || value[0] > INT_MAX || !value[1] || !value[2] || value[2] > UINT32_MAX ||
        !value[3] || !value[4] || value[4] > UINT32_MAX || !value[5] || value[5] > INT_MAX ||
        !value[6] || !value[7] || value[7] > 30) return false;
    *c = (struct config){ args[0], (pid_t)value[0], (pid_t)value[5], value[1], value[6], value[3],
                         (uint32_t)value[2], (uint32_t)value[4], (uint32_t)value[7] };
    return true;
}
static bool owned_client_config(char *filename, size_t capacity) {
    static const char body[] =
        "context.properties = { core.daemon = false support.dbus = false remote.intention = generic }\n"
        "context.spa-libs = {\n"
        "  support.* = support/libspa-support\n"
        "}\n"
        "context.modules = [\n"
        "  { name = libpipewire-module-protocol-native }\n"
        "  { name = libpipewire-module-client-node }\n"
        "]\n"
        "context.objects = []\ncontext.exec = []\n"
        "filter.properties = { node.autoconnect = false node.dont-reconnect = true node.dont-fallback = true }\n"
        "filter.rules = []\n";
    char directory[] = ROOT "/rx-verifier-client-XXXXXX";
    if (!mkdtemp(directory)) return false;
    if (snprintf(filename, capacity, "%s/client.conf", directory) >= (int)capacity) return false;
    int fd = open(filename, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return false;
    size_t offset = 0;
    while (offset < sizeof(body) - 1) {
        ssize_t n = write(fd, body + offset, sizeof(body) - 1 - offset);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { close(fd); return false; }
        offset += (size_t)n;
    }
    if (close(fd) < 0) return false;
    char no_server[PATH_MAX];
    if (snprintf(no_server, sizeof(no_server), "%s/no-named-server", directory) >= (int)sizeof(no_server)) return false;
    struct stat s;
    if (lstat(no_server, &s) == 0 || errno != ENOENT) return false;
    /* The launcher must also use an allowlisted environment before exec to
     * exclude dynamic-loader injection. Nothing inherited is read or copied. */
    if (clearenv() != 0 || setenv("PATH", "/usr/bin:/bin", 1) != 0 || setenv("LANG", "C", 1) != 0 ||
        setenv("PIPEWIRE_CONFIG_DIR", directory, 1) != 0 ||
        setenv("PIPEWIRE_CONFIG_NAME", filename, 1) != 0 ||
        setenv("PIPEWIRE_RUNTIME_DIR", directory, 1) != 0 ||
        setenv("PIPEWIRE_DAEMON", "false", 1) != 0 ||
        setenv("PIPEWIRE_AUTOCONNECT", "false", 1) != 0 ||
        setenv("PIPEWIRE_REMOTE", no_server, 1) != 0) return false;
    printf("TIER0_RX_CLIENT_CONFIG {\"path\":\"%s\",\"owned_full_config\":true,\"named_connect_forbidden\":true}\n", filename);
    fflush(stdout);
    return true;
}
static int connect_exact(const struct config *c) {
    if (!process_same_user(c->peer_pid, c->peer_start)) return -1;
    struct stat s;
    if (lstat(c->remote, &s) < 0 || !S_ISSOCK(s.st_mode) || s.st_uid != geteuid()) return -1;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) return -1;
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    memcpy(addr.sun_path, c->remote, strlen(c->remote) + 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        if (errno != EINPROGRESS) { close(fd); return -1; }
        struct pollfd p = { .fd = fd, .events = POLLOUT };
        int error = 0; socklen_t length = sizeof(error);
        if (poll(&p, 1, 3000) != 1 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0 || error) {
            close(fd); return -1;
        }
    }
    struct ucred cred; socklen_t length = sizeof(cred);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &length) < 0 || length != sizeof(cred) ||
        cred.pid != c->peer_pid || cred.uid != geteuid() || !process_same_user(c->peer_pid, c->peer_start)) {
        close(fd); return -1;
    }
    return fd;
}
int main(int argc, char **argv) {
    struct data d = { .self_id = NONE, .pending_sync = -1, .stage = DISCOVER };
    for (unsigned c = 0; c < 2; ++c) d.owned_links[c].id = NONE;
    char command[1024], *arguments[9], *save = NULL;
    if (argc == 1 || (argc == 2 && !strcmp(argv[1], "--prepare"))) {
        puts("{\"mode\":\"inert-preparation\",\"node_name\":\"" RX_NAME "\",\"native_only\":true,\"autoconnect\":false,\"fallback\":false,\"measurement_started\":false}");
        return 0;
    }
    if (geteuid() == 0 || getuid() != geteuid()) { fputs("unprivileged configured desktop UID required\n", stderr); return 2; }
    if (argc == 2 && !strcmp(argv[1], "--control")) {
        printf("TIER0_RX_VERIFIER_WAITING {\"pid\":%ld,\"uid\":%ld,\"start_ticks\":%llu,\"measurement_started\":false}\n",
               (long)getpid(), (long)geteuid(), (unsigned long long)process_start(getpid()));
        fflush(stdout);
        alarm(60);
        if (!fgets(command, sizeof(command), stdin) || !strchr(command, '\n')) return 2;
        alarm(0);
        char *token = strtok_r(command, " \t\r\n", &save);
        if (!token || strcmp(token, "RECORD")) return 2;
        for (unsigned i = 0; i < 9; ++i) { arguments[i] = strtok_r(NULL, " \t\r\n", &save); if (!arguments[i]) return 2; }
        if (strtok_r(NULL, " \t\r\n", &save) || !config_from(arguments, &d.c)) return 2;
    } else if (argc == 11 && !strcmp(argv[1], "--record")) {
        if (!config_from(argv + 2, &d.c)) return 2;
    } else {
        fputs("Usage: verifier [--prepare | --control | --record REMOTE PEER_PID PEER_START NODE_ID NODE_SERIAL CLIENT_ID OWNER_PID OWNER_START SECONDS]\n", stderr);
        return 2;
    }
    if (!process_same_user(d.c.owner_pid, d.c.owner_start)) { fputs("RX owner identity not current\n", stderr); return 2; }
    int fd = connect_exact(&d.c);
    if (fd < 0) { fputs("exact native server identity unavailable; no fallback\n", stderr); return 2; }
    d.capacity = (size_t)d.c.seconds * RATE;
    d.pcm = malloc(d.capacity * 2 * sizeof(int16_t));
    if (!d.pcm) { close(fd); return 2; }
    char client_config[PATH_MAX];
    if (!owned_client_config(client_config, sizeof(client_config))) {
        close(fd); free(d.pcm); fputs("owned native client configuration unavailable; no fallback\n", stderr); return 2;
    }
    pw_init(NULL, NULL);
    d.main = pw_main_loop_new(NULL);
    if (!d.main) { close(fd); free(d.pcm); return 2; }
    d.loop = pw_main_loop_get_loop(d.main);
    d.control = pw_loop_add_event(d.loop, control_event, &d);
    d.timer = pw_loop_add_timer(d.loop, timer_event, &d);
    struct pw_properties *context_props = pw_properties_new("config.name", client_config,
        "core.daemon", "false", "support.dbus", "false", "remote.intention", "generic", NULL);
    if (!context_props) { fail(&d, "cannot allocate explicit context policy"); goto cleanup; }
    d.context = pw_context_new(d.loop, context_props, 0);
    if (!d.control || !d.timer || !d.context) { fail(&d, "cannot create bounded native client context"); goto cleanup; }
    struct pw_properties *core_props = pw_properties_new(PW_KEY_APP_NAME, "RINA exact-owned-RX verifier", NULL);
    if (!core_props) { fail(&d, "cannot allocate explicit native client properties"); goto cleanup; }
    d.core = pw_context_connect_fd(d.context, fd, core_props, 0);
    fd = -1;
    if (!d.core) { fail(&d, "cannot connect exact native socket"); goto cleanup; }
    pw_core_add_listener(d.core, &d.core_listener, &core_events, &d);
    d.registry = pw_core_get_registry(d.core, PW_VERSION_REGISTRY, 0);
    if (!d.registry) { fail(&d, "cannot observe exact target identities"); goto cleanup; }
    pw_registry_add_listener(d.registry, &d.registry_listener, &registry_events, &d);
    struct pw_properties *filter_props = pw_properties_new(PW_KEY_NODE_NAME, VERIFIER_NAME, PW_KEY_MEDIA_TYPE, "Audio",
        PW_KEY_MEDIA_CATEGORY, "Capture", PW_KEY_MEDIA_ROLE, "DSP",
        PW_KEY_MEDIA_CLASS, "Stream/Input/Audio", PW_KEY_NODE_AUTOCONNECT, "false",
        PW_KEY_NODE_DONT_RECONNECT, "true", "node.dont-fallback", "true",
        PW_KEY_NODE_RATE, "1/48000", PW_KEY_NODE_LATENCY, "1024/48000", NULL);
    if (!filter_props) { fail(&d, "cannot allocate explicit receiver policy"); goto cleanup; }
    d.filter = pw_filter_new(d.core, VERIFIER_NAME, filter_props);
    if (!d.filter) { fail(&d, "cannot create inactive exact-monitor receiver"); goto cleanup; }
    pw_filter_add_listener(d.filter, &d.filter_listener, &filter_events, &d);
    for (unsigned c = 0; c < 2; ++c) {
        struct pw_properties *port_props = pw_properties_new(PW_KEY_FORMAT_DSP, "32 bit float mono audio",
            PW_KEY_PORT_NAME, c ? "input_FR" : "input_FL", "audio.channel", c ? "FR" : "FL", NULL);
        if (!port_props) { fail(&d, "cannot allocate exact receiver channel policy"); goto cleanup; }
        d.input_data[c] = pw_filter_add_port(d.filter, PW_DIRECTION_INPUT, PW_FILTER_PORT_FLAG_MAP_BUFFERS,
            sizeof(struct filter_port), port_props, NULL, 0);
        if (!d.input_data[c]) { fail(&d, "cannot create isolated receiver input port"); goto cleanup; }
        d.input_data[c]->d = &d; d.input_data[c]->channel = c;
    }
    pw_loop_add_signal(d.loop, SIGINT, signal_event, &d);
    pw_loop_add_signal(d.loop, SIGTERM, signal_event, &d);
    d.launch_time = now();
    struct timespec interval = { .tv_sec = 0, .tv_nsec = 100000000 };
    pw_loop_update_timer(d.loop, d.timer, &interval, &interval, false);
    alarm(d.c.seconds + 10);
    if (pw_filter_connect(d.filter, PW_FILTER_FLAG_INACTIVE | PW_FILTER_FLAG_RT_PROCESS, NULL, 0) < 0) {
        fail(&d, "cannot connect inactive receiver"); goto cleanup;
    }
    schedule_sync(&d);
    pw_main_loop_run(d.main);
cleanup:
    atomic_store_explicit(&d.armed, false, memory_order_release);
    d.cleaning = true;
    if (d.filter) pw_filter_set_active(d.filter, false);
    for (unsigned c = 0; c < 2; ++c) {
        if (d.owned_links[c].proxy) pw_proxy_destroy(d.owned_links[c].proxy);
        if (d.rx[c].proxy) pw_proxy_destroy((struct pw_proxy *)d.rx[c].proxy);
        if (d.input[c].proxy) pw_proxy_destroy((struct pw_proxy *)d.input[c].proxy);
    }
    if (d.self_node) pw_proxy_destroy((struct pw_proxy *)d.self_node);
    if (d.filter) pw_filter_destroy(d.filter);
    if (d.target) pw_proxy_destroy((struct pw_proxy *)d.target);
    if (d.owner) pw_proxy_destroy((struct pw_proxy *)d.owner);
    if (d.registry) pw_proxy_destroy((struct pw_proxy *)d.registry);
    if (d.core) pw_core_disconnect(d.core);
    if (d.context) pw_context_destroy(d.context);
    if (d.main) pw_main_loop_destroy(d.main);
    if (fd >= 0) close(fd);
    alarm(0);
    bool ok = d.success && !failed(&d) && process_same_user(d.c.owner_pid, d.c.owner_start);
    if (ok) ok = save_capture(&d);
    if (!ok) fprintf(stderr, "RX verification stopped without a capture artifact: %s\n",
                     atomic_load(&d.failure) ? atomic_load(&d.failure) : "incomplete or unsaved measurement");
    explicit_bzero(d.pcm, d.capacity * 2 * sizeof(int16_t));
    free(d.pcm);
    pw_deinit();
    return ok ? 0 : 1;
}
