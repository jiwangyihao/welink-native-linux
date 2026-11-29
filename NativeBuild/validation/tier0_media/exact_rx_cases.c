#define _GNU_SOURCE
/* Parent-run, no-device control cases for native verifier v9.
 * Compile with VERIFIER_SOURCE_FILE naming the reviewed verifier source whose
 * SHA-256 is 610ea46e759a876aa36760f4d878addd003fcd0d76dc5961ca9ce6be7f8c6490.
 * Native activation/sync/quit/buffer calls below are in-memory call records.
 * These are policy/state-machine cases, never capture or peer-reception evidence.
 * The author has not built or executed this harness.
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <pipewire/pipewire.h>
#include <pipewire/filter.h>

#ifndef VERIFIER_SOURCE_FILE
#error Define VERIFIER_SOURCE_FILE as the quoted absolute path of the reviewed native verifier v9 source.
#endif

static int model_set_active(struct pw_filter *, bool);
static int model_sync(struct pw_core *, uint32_t, int);
static void model_quit(void);
static void *model_buffer(void *, uint32_t);
static void *model_bind(struct pw_registry *, uint32_t, const char *, uint32_t, size_t);
static int model_node_listener(struct pw_node *, struct spa_hook *, const struct pw_node_events *, void *);
static uint32_t model_filter_id(struct pw_filter *);

#ifdef pw_core_sync
#undef pw_core_sync
#endif
#define pw_core_sync model_sync
#define pw_filter_set_active model_set_active
#define pw_main_loop_quit(loop) model_quit()
#define pw_filter_get_dsp_buffer model_buffer
#ifdef pw_registry_bind
#undef pw_registry_bind
#endif
#ifdef pw_node_add_listener
#undef pw_node_add_listener
#endif
#define pw_registry_bind model_bind
#define pw_node_add_listener model_node_listener
#define pw_filter_get_node_id model_filter_id
#define main rina_verifier_entry_for_tests
#include VERIFIER_SOURCE_FILE
#undef main
#undef pw_registry_bind
#undef pw_node_add_listener
#undef pw_filter_get_node_id
#undef pw_core_sync
#undef pw_filter_set_active
#undef pw_main_loop_quit
#undef pw_filter_get_dsp_buffer

static struct {
    unsigned activate, deactivate, sync, quit, buffer, bind, listen;
    uint32_t filter_id, last_bound;
    int seq, activation_result;
} calls;

static void *model_bind(struct pw_registry *registry, uint32_t id, const char *type, uint32_t version, size_t size) {
    (void)registry; (void)type; (void)version; (void)size;
    ++calls.bind; calls.last_bound = id;
    return (void *)(uintptr_t)3;
}
static int model_node_listener(struct pw_node *node, struct spa_hook *hook, const struct pw_node_events *events, void *data) {
    (void)node; (void)hook; (void)events; (void)data;
    ++calls.listen; return 0;
}
static uint32_t model_filter_id(struct pw_filter *filter) { (void)filter; return calls.filter_id; }

static int model_set_active(struct pw_filter *filter, bool active) {
    (void)filter;
    if (active) { ++calls.activate; return calls.activation_result; }
    ++calls.deactivate;
    return 0;
}
static int model_sync(struct pw_core *core, uint32_t id, int seq) {
    (void)core; (void)id; (void)seq;
    ++calls.sync;
    return ++calls.seq;
}
static void model_quit(void) { ++calls.quit; }
static void *model_buffer(void *port, uint32_t frames) {
    (void)port; (void)frames;
    ++calls.buffer;
    return NULL;
}

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "%s:%d: %s\n", __func__, __LINE__, #condition); \
        return false; \
    } \
} while (0)

static bool fixture(struct data *d) {
    memset(d, 0, sizeof(*d));
    memset(&calls, 0, sizeof(calls));
    calls.seq = 100;
    atomic_init(&d->armed, false);
    atomic_init(&d->full, false);
    atomic_init(&d->failure, (const char *)NULL);
    atomic_init(&d->frames, 0);
    uint64_t start = process_start(getpid());
    CHECK(start != 0);
    d->c.owner_pid = d->c.peer_pid = getpid();
    d->c.owner_start = d->c.peer_start = start;
    d->c.node_id = 50;
    d->c.node_serial = 500;
    d->c.client_id = 60;
    d->c.seconds = 2;
    d->self_id = 75;
    d->stage = LINKING;
    d->pending_sync = -1;
    d->target_ok = d->owner_ok = d->self_ok = true;
    d->filter = (struct pw_filter *)(uintptr_t)1;
    d->capacity = 2 * RATE;
    d->launch_time = now();
    for (unsigned c = 0; c < 2; ++c) {
        d->ports[c * 2] = (struct port_record){ .live = true, .input = false, .monitor = true,
            .id = 100 + c, .node = 50, .serial = 1000 + c, .channel = (int)c };
        d->ports[c * 2 + 1] = (struct port_record){ .live = true, .input = true, .monitor = false,
            .id = 200 + c, .node = 75, .serial = 2000 + c, .channel = (int)c };
        d->rx[c].d = d;
        d->rx[c].pin = d->ports[c * 2];
        d->rx[c].info_ok = true;
        d->rx[c].proxy = (struct pw_port *)(uintptr_t)1;
        d->input[c].d = d;
        d->input[c].pin = d->ports[c * 2 + 1];
        d->input[c].info_ok = true;
        d->input[c].proxy = (struct pw_port *)(uintptr_t)1;
        d->owned_links[c].d = d;
        d->owned_links[c].channel = c;
        d->owned_links[c].id = 300 + c;
        d->owned_links[c].state = PW_LINK_STATE_INIT;
        d->links[c] = (struct link_record){ true, 300 + c, 200 + c, 100 + c };
    }
    return true;
}

static bool reach_arming_barrier(struct data *d, int *old_seq) {
    drive(d);
    CHECK(!failed(d));
    CHECK(d->stage == NEGOTIATING && !atomic_load(&d->armed));
    CHECK(calls.activate == 1 && d->pending_sync > 0);
    *old_seq = d->pending_sync;
    struct pw_link_info left = { .state = PW_LINK_STATE_PAUSED };
    struct pw_link_info right = { .state = PW_LINK_STATE_ACTIVE };
    link_info(&d->owned_links[0], &left);
    link_info(&d->owned_links[1], &right);
    core_done(d, PW_ID_CORE, *old_seq);
    CHECK(!failed(d));
    CHECK(d->stage == ARMING && !atomic_load(&d->armed));
    CHECK(d->pending_sync > *old_seq && d->capture_deadline == 0);
    return true;
}

static bool inert_default(void) {
    memset(&calls, 0, sizeof(calls));
    char *argv[] = { (char *)"verifier-no-device-case", NULL };
    CHECK(rina_verifier_entry_for_tests(1, argv) == 0);
    CHECK(calls.activate == 0 && calls.sync == 0 && calls.buffer == 0);
    return true;
}
static bool bound_links_activate_unarmed(void) {
    struct data d;
    CHECK(fixture(&d));
    drive(&d);
    CHECK(!failed(&d) && d.stage == NEGOTIATING);
    CHECK(calls.activate == 1 && calls.sync == 1);
    CHECK(!atomic_load(&d.armed) && atomic_load(&d.frames) == 0 && d.capture_deadline == 0);
    struct spa_io_position position = {0};
    position.clock.rate.num = 1;
    position.clock.rate.denom = RATE;
    position.clock.duration = 16;
    process_audio(&d, &position);
    CHECK(calls.buffer == 0 && atomic_load(&d.frames) == 0);
    return true;
}
static bool wrong_monitor_rejects_before_activation(void) {
    struct data d;
    CHECK(fixture(&d));
    d.ports[0].monitor = false;
    drive(&d);
    CHECK(failed(&d) && calls.activate == 0 && calls.sync == 0 && !atomic_load(&d.armed));
    return true;
}
static bool activation_failure_cannot_arm(void) {
    struct data d;
    CHECK(fixture(&d));
    calls.activation_result = -EIO;
    drive(&d);
    CHECK(failed(&d) && calls.activate == 1 && calls.sync == 0 && !atomic_load(&d.armed));
    CHECK(d.capture_deadline == 0 && atomic_load(&d.frames) == 0);
    return true;
}
static bool unnegotiated_links_cannot_arm(void) {
    struct data d;
    CHECK(fixture(&d));
    drive(&d);
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(!failed(&d) && d.stage == NEGOTIATING && !atomic_load(&d.armed));
    CHECK(d.capture_deadline == 0 && calls.activate == 1 && calls.buffer == 0);
    return true;
}
static bool fresh_post_negotiation_barrier_required(void) {
    struct data d;
    int old_seq;
    CHECK(fixture(&d) && reach_arming_barrier(&d, &old_seq));
    int fresh_seq = d.pending_sync;
    core_done(&d, PW_ID_CORE, old_seq);
    CHECK(d.stage == ARMING && !atomic_load(&d.armed) && d.pending_sync == fresh_seq);
    core_done(&d, PW_ID_CORE, fresh_seq);
    CHECK(!failed(&d) && d.stage == ACTIVE && atomic_load(&d.armed));
    CHECK(d.capture_deadline > 0 && calls.activate == 1 && calls.buffer == 0);
    return true;
}
static bool target_loss_during_arming_stops_owned_filter(void) {
    struct data d;
    int old_seq;
    CHECK(fixture(&d) && reach_arming_barrier(&d, &old_seq));
    int pending = d.pending_sync;
    registry_remove(&d, d.c.node_id);
    core_done(&d, PW_ID_CORE, pending);
    CHECK(failed(&d) && !atomic_load(&d.armed) && !d.success);
    control_event(&d, 1);
    CHECK(calls.deactivate == 1 && calls.quit == 1 && calls.buffer == 0);
    return true;
}
static bool changed_port_cannot_cross_arming_barrier(void) {
    struct data d;
    int old_seq;
    CHECK(fixture(&d) && reach_arming_barrier(&d, &old_seq));
    ++d.ports[0].serial;
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(failed(&d) && !atomic_load(&d.armed) && d.capture_deadline == 0 && !d.success);
    return true;
}
static bool unexpected_link_during_negotiation_rejects(void) {
    struct data d;
    CHECK(fixture(&d));
    drive(&d);
    struct spa_dict_item items[] = {
        SPA_DICT_ITEM_INIT(PW_KEY_LINK_INPUT_PORT, "200"),
        SPA_DICT_ITEM_INIT(PW_KEY_LINK_OUTPUT_PORT, "999")
    };
    struct spa_dict properties = SPA_DICT_INIT(items, 2);
    registry_global(&d, 400, 0, PW_TYPE_INTERFACE_Link, PW_VERSION_LINK, &properties);
    CHECK(failed(&d) && !atomic_load(&d.armed) && d.capture_deadline == 0 && calls.buffer == 0);
    return true;
}
static bool startup_timeout_includes_negotiation(void) {
    struct data d;
    CHECK(fixture(&d));
    drive(&d);
    d.launch_time = now() - 6;
    timer_event(&d, 1);
    CHECK(failed(&d) && !atomic_load(&d.armed) && !d.success && calls.buffer == 0);
    return true;
}
static bool finalization_requires_its_own_fresh_barrier(void) {
    struct data d;
    int old_seq;
    CHECK(fixture(&d) && reach_arming_barrier(&d, &old_seq));
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(d.stage == ACTIVE && atomic_load(&d.armed));
    d.pending_sync = 77;
    atomic_store(&d.frames, 1);
    atomic_store(&d.full, true);
    control_event(&d, 1);
    CHECK(d.stage == FINALIZING && !atomic_load(&d.armed) && d.pending_sync != 77);
    int fresh = d.pending_sync;
    core_done(&d, PW_ID_CORE, 77);
    CHECK(!d.success && d.pending_sync == fresh);
    ++d.ports[0].serial;
    core_done(&d, PW_ID_CORE, fresh);
    CHECK(failed(&d) && !d.success && calls.buffer == 0);
    return true;
}

static bool discovery_fixture(struct data *d) {
    CHECK(fixture(d));
    d->stage = DISCOVER; d->self_id = NONE; d->self_ok = false;
    d->registry = (struct pw_registry *)(uintptr_t)1;
    calls.filter_id = 75;
    return true;
}
static void announce_receiver(struct data *d, uint32_t id, const char *serial) {
    struct spa_dict_item items[] = {
        { PW_KEY_NODE_NAME, VERIFIER_NAME },
        { PW_KEY_MEDIA_CLASS, "Stream/Input/Audio" },
        { PW_KEY_OBJECT_SERIAL, serial }
    };
    const struct spa_dict p = SPA_DICT_INIT_ARRAY(items);
    registry_global(d, id, 0, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, &p);
}
static bool bound_before_announcement_waits(void) {
    struct data d; CHECK(discovery_fixture(&d));
    filter_state(&d, PW_FILTER_STATE_CONNECTING, PW_FILTER_STATE_PAUSED, NULL);
    CHECK(!failed(&d) && calls.bind == 0);
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(calls.bind == 0 && d.self_node == NULL);
    announce_receiver(&d, 75, "1500");
    CHECK(!failed(&d) && calls.bind == 0);
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(!failed(&d) && calls.bind == 1 && calls.last_bound == 75 && calls.listen == 1);
    CHECK(!d.self_ok && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool announcement_before_bound_waits(void) {
    struct data d; CHECK(discovery_fixture(&d));
    announce_receiver(&d, 75, "1500");
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(!failed(&d) && calls.bind == 0);
    filter_state(&d, PW_FILTER_STATE_CONNECTING, PW_FILTER_STATE_PAUSED, NULL);
    CHECK(calls.bind == 0);
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(!failed(&d) && calls.bind == 1 && calls.last_bound == 75 && calls.listen == 1);
    CHECK(!atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool wrong_receiver_announcement_rejected(void) {
    struct data d; CHECK(discovery_fixture(&d));
    filter_state(&d, PW_FILTER_STATE_CONNECTING, PW_FILTER_STATE_PAUSED, NULL);
    announce_receiver(&d, 76, "1500");
    CHECK(failed(&d) && calls.bind == 0 && calls.buffer == 0);
    return true;
}
static bool receiver_serial_change_rejected(void) {
    struct data d; CHECK(discovery_fixture(&d));
    filter_state(&d, PW_FILTER_STATE_CONNECTING, PW_FILTER_STATE_PAUSED, NULL);
    announce_receiver(&d, 75, "1500");
    core_done(&d, PW_ID_CORE, d.pending_sync);
    CHECK(!failed(&d) && calls.bind == 1);
    struct spa_dict_item items[] = {
        { PW_KEY_NODE_NAME, VERIFIER_NAME },
        { PW_KEY_MEDIA_CLASS, "Stream/Input/Audio" },
        { PW_KEY_OBJECT_SERIAL, "1501" },
        { PW_KEY_NODE_AUTOCONNECT, "false" },
        { PW_KEY_NODE_DONT_RECONNECT, "true" },
        { "node.dont-fallback", "true" }
    };
    struct spa_dict p = SPA_DICT_INIT_ARRAY(items);
    struct pw_node_info info = { .id = d.self_id, .change_mask = PW_NODE_CHANGE_MASK_ALL,
        .props = &p, .n_input_ports = 2, .n_output_ports = 0 };
    self_info(&d, &info);
    CHECK(failed(&d) && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}

static void input_port_update(struct data *d, uint64_t mask, enum pw_direction direction,
                              const char *serial, bool include_properties) {
    struct spa_dict_item items[] = {
        { PW_KEY_NODE_ID, "75" }, { PW_KEY_OBJECT_SERIAL, serial },
        { PW_KEY_PORT_DIRECTION, "in" }, { PW_KEY_PORT_MONITOR, "false" },
        { "audio.channel", "FL" }
    };
    struct spa_dict properties = SPA_DICT_INIT_ARRAY(items);
    struct spa_dict empty = SPA_DICT_INIT(NULL, 0);
    struct pw_port_info info = { .id = d->input[0].pin.id, .direction = direction,
        .change_mask = mask, .props = include_properties ? &properties : &empty };
    port_info(&d->input[0], &info);
}
static bool params_only_preserves_verified_identity(void) {
    struct data d; CHECK(fixture(&d)); d.input[0].info_ok = false;
    input_port_update(&d, PW_PORT_CHANGE_MASK_PROPS, PW_DIRECTION_INPUT, "2000", true);
    CHECK(!failed(&d) && d.input[0].info_ok);
    input_port_update(&d, PW_PORT_CHANGE_MASK_PARAMS, PW_DIRECTION_INPUT, "2000", false);
    CHECK(!failed(&d) && d.input[0].info_ok && calls.buffer == 0);
    return true;
}
static bool params_only_cannot_establish_identity(void) {
    struct data d; CHECK(fixture(&d)); d.input[0].info_ok = false;
    input_port_update(&d, PW_PORT_CHANGE_MASK_PARAMS, PW_DIRECTION_INPUT, "2000", false);
    CHECK(!failed(&d) && !d.input[0].info_ok && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool params_only_wrong_direction_rejected(void) {
    struct data d; CHECK(fixture(&d));
    input_port_update(&d, PW_PORT_CHANGE_MASK_PARAMS, PW_DIRECTION_OUTPUT, "2000", false);
    CHECK(failed(&d) && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool changed_port_property_identity_rejected(void) {
    struct data d; CHECK(fixture(&d));
    input_port_update(&d, PW_PORT_CHANGE_MASK_PROPS, PW_DIRECTION_INPUT, "2001", true);
    CHECK(failed(&d) && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}

static bool node_update_fixture(struct data *d) {
    CHECK(fixture(d));
    d->self_announced = true; d->self_registry_id = d->self_id;
    d->self_registry_serial = 1500; d->self_ok = false;
    return true;
}
static void receiver_node_update(struct data *d, uint64_t mask, uint32_t inputs,
                                 uint32_t outputs, bool include_properties, const char *fallback) {
    struct spa_dict_item items[] = {
        { PW_KEY_NODE_NAME, VERIFIER_NAME }, { PW_KEY_MEDIA_CLASS, "Stream/Input/Audio" },
        { PW_KEY_OBJECT_SERIAL, "1500" }, { PW_KEY_NODE_AUTOCONNECT, "false" },
        { PW_KEY_NODE_DONT_RECONNECT, "true" }, { "node.dont-fallback", fallback }
    };
    struct spa_dict properties = SPA_DICT_INIT_ARRAY(items);
    struct spa_dict empty = SPA_DICT_INIT(NULL, 0);
    struct pw_node_info info = { .id = d->self_id, .change_mask = mask,
        .n_input_ports = inputs, .n_output_ports = outputs, .state = PW_NODE_STATE_RUNNING,
        .props = include_properties ? &properties : &empty };
    self_info(d, &info);
}
static bool node_params_and_state_preserve_proof(void) {
    struct data d; CHECK(node_update_fixture(&d));
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_ALL, 2, 0, true, "true");
    CHECK(!failed(&d) && d.self_ok);
    d.stage = NEGOTIATING;
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_PARAMS, 0, 0, false, "true");
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_STATE, 0, 0, false, "true");
    CHECK(!failed(&d) && d.self_ok && d.self_inputs == 2 && d.self_outputs == 0 && calls.buffer == 0);
    return true;
}
static bool node_params_cannot_create_initial_proof(void) {
    struct data d; CHECK(node_update_fixture(&d));
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_PARAMS, 0, 0, false, "true");
    CHECK(!failed(&d) && !d.self_ok && !d.self_policy_known && !atomic_load(&d.armed));
    return true;
}
static bool real_node_layout_change_rejected(void) {
    struct data d; CHECK(node_update_fixture(&d));
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_ALL, 2, 0, true, "true");
    CHECK(d.self_ok && !failed(&d)); d.stage = NEGOTIATING;
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_INPUT_PORTS, 1, 0, false, "true");
    CHECK(failed(&d) && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool real_node_policy_change_rejected(void) {
    struct data d; CHECK(node_update_fixture(&d));
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_ALL, 2, 0, true, "true");
    CHECK(d.self_ok && !failed(&d));
    receiver_node_update(&d, PW_NODE_CHANGE_MASK_PROPS, 0, 0, true, "false");
    CHECK(failed(&d) && !atomic_load(&d.armed) && calls.buffer == 0);
    return true;
}
static bool rx_params_preserve_but_do_not_grant_proof(void) {
    struct data d; CHECK(fixture(&d));
    struct spa_dict empty = SPA_DICT_INIT(NULL, 0);
    struct pw_node_info info = { .id = d.c.node_id, .change_mask = PW_NODE_CHANGE_MASK_PARAMS, .props = &empty };
    target_info(&d, &info);
    CHECK(!failed(&d) && d.target_ok);
    d.target_ok = false; target_info(&d, &info);
    CHECK(!failed(&d) && !d.target_ok && calls.buffer == 0);
    return true;
}

static bool only_private_remote_accepted(void) {
    char *arguments[] = { "/run/tier0-media/pw/tier0-pw", "2", "3", "4", "5", "6", "7", "8", "5" };
    struct config configured;
    CHECK(config_from(arguments, &configured));
    const char *forbidden[] = { "default", "pipewire-0", "/run/user/1000/pipewire-0", "/run/tier0-media/pulse/native" };
    for (unsigned i = 0; i < sizeof(forbidden) / sizeof(forbidden[0]); ++i) {
        arguments[0] = (char *)forbidden[i];
        CHECK(!config_from(arguments, &configured));
    }
    return true;
}

int main(void) {
    static const struct { const char *name; bool (*run)(void); } cases[] = {
        { "only private native remote", only_private_remote_accepted },
        { "node params/state preserve proof", node_params_and_state_preserve_proof },
        { "node params cannot grant proof", node_params_cannot_create_initial_proof },
        { "real node layout change", real_node_layout_change_rejected },
        { "real node policy change", real_node_policy_change_rejected },
        { "RX params preserve without granting", rx_params_preserve_but_do_not_grant_proof },
        { "params-only preserves port proof", params_only_preserves_verified_identity },
        { "params-only cannot grant initial proof", params_only_cannot_establish_identity },
        { "params-only direction conflict", params_only_wrong_direction_rejected },
        { "changed bound port identity", changed_port_property_identity_rejected },
        { "bound before registry announcement", bound_before_announcement_waits },
        { "registry announcement before bound", announcement_before_bound_waits },
        { "wrong receiver announcement", wrong_receiver_announcement_rejected },
        { "receiver serial replacement", receiver_serial_change_rejected },
        { "inert default", inert_default },
        { "bound links activate unarmed", bound_links_activate_unarmed },
        { "wrong monitor rejected before activation", wrong_monitor_rejects_before_activation },
        { "activation failure cannot arm", activation_failure_cannot_arm },
        { "unnegotiated links cannot arm", unnegotiated_links_cannot_arm },
        { "fresh post-negotiation barrier", fresh_post_negotiation_barrier_required },
        { "target loss during arming", target_loss_during_arming_stops_owned_filter },
        { "changed pinned port during arming", changed_port_cannot_cross_arming_barrier },
        { "unexpected negotiation link", unexpected_link_during_negotiation_rejects },
        { "negotiation startup timeout", startup_timeout_includes_negotiation },
        { "fresh finalization barrier", finalization_requires_its_own_fresh_barrier }
    };
    unsigned failures = 0;
    for (unsigned i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i)
        if (!cases[i].run()) { fprintf(stderr, "Control case failed: %s\n", cases[i].name); ++failures; }
    if (failures) return 1;
    printf("%zu no-device control cases matched expectations; native backend calls were modeled, no capture or peer validation performed\n",
           sizeof(cases) / sizeof(cases[0]));
    return 0;
}
