/* Release one held camera-portal connection with its whole permission set at once.
 *
 * Connections to the graph's -portal socket are restricted: PipeWire queues
 * everything they send until permissions arrive. This applies them in a single
 * update, so the camera is visible before the connection is ever used. pw-cli
 * can only set one object at a time.
 *
 *     fleet-grant CLIENT SERIAL FACTORY CAMERA [ignored...]    (CAMERA 0: none)
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <pipewire/pipewire.h>

struct grant {
    struct pw_main_loop *loop;
    struct pw_registry *registry;
    uint32_t client, factory, camera;
    const char *serial;
    int pending, result;
};

static void global(void *data, uint32_t id, uint32_t permissions, const char *type,
                   uint32_t version, const struct spa_dict *props)
{
    struct grant *g = data;
    const char *serial = props ? spa_dict_lookup(props, PW_KEY_OBJECT_SERIAL) : NULL;

    /* Ids are reused; the serial pins the connection the caller saw. */
    if (id != g->client || strcmp(type, PW_TYPE_INTERFACE_Client) || !serial || strcmp(serial, g->serial))
        return;
    struct pw_permission allow[] = {
        PW_PERMISSION_INIT(PW_ID_ANY, 0),
        PW_PERMISSION_INIT(PW_ID_CORE, PW_PERM_R | PW_PERM_W | PW_PERM_X),
        PW_PERMISSION_INIT(g->factory, PW_PERM_R),
        PW_PERMISSION_INIT(g->camera, PW_PERM_R | PW_PERM_X),
    };
    struct pw_client *client = pw_registry_bind(g->registry, id, type, PW_VERSION_CLIENT, 0);
    if (client && pw_client_update_permissions(client, g->camera ? 4 : 3, allow) >= 0)
        g->result = 0;
}

static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = global,
};

static void done(void *data, uint32_t id, int seq)
{
    struct grant *g = data;
    if (id == PW_ID_CORE && seq == g->pending)
        pw_main_loop_quit(g->loop);
}

static void error(void *data, uint32_t id, int seq, int res, const char *message)
{
    struct grant *g = data;
    fprintf(stderr, "fleet-grant: %s\n", message);
    g->result = 1;
    pw_main_loop_quit(g->loop);
}

static const struct pw_core_events core_events = {
    PW_VERSION_CORE_EVENTS,
    .done = done,
    .error = error,
};

/* One roundtrip: everything sent before it has been handled when it returns. */
static void sync_core(struct grant *g, struct pw_core *core)
{
    g->pending = pw_core_sync(core, PW_ID_CORE, 0);
    pw_main_loop_run(g->loop);
}

int main(int argc, char *argv[])
{
    if (argc < 5) {
        fprintf(stderr, "usage: fleet-grant CLIENT SERIAL FACTORY CAMERA\n");
        return 2;
    }
    struct grant g = {
        .client = strtoul(argv[1], NULL, 10), .serial = argv[2],
        .factory = strtoul(argv[3], NULL, 10), .camera = strtoul(argv[4], NULL, 10),
        .result = 1,
    };
    pw_init(NULL, NULL);
    g.loop = pw_main_loop_new(NULL);
    struct pw_context *context = g.loop ? pw_context_new(pw_main_loop_get_loop(g.loop), NULL, 0) : NULL;
    struct pw_core *core = context ? pw_context_connect(context, NULL, 0) : NULL;
    if (!core) {
        perror("fleet-grant");
        return 1;
    }
    struct spa_hook core_listener, registry_listener;
    pw_core_add_listener(core, &core_listener, &core_events, &g);
    g.registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
    pw_registry_add_listener(g.registry, &registry_listener, &registry_events, &g);
    sync_core(&g, core); /* list globals, binding the client */
    sync_core(&g, core); /* flush the update */
    pw_context_destroy(context);
    pw_main_loop_destroy(g.loop);
    pw_deinit();
    return g.result;
}
