#define _POSIX_C_SOURCE 200809L
#include <linux/input-event-codes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <xkbcommon/xkbcommon.h>
#include "fleet_input_seat.h"

static struct wl_seat *seat;
static struct zwp_virtual_keyboard_manager_v1 *keyboards;
static struct zwlr_virtual_pointer_manager_v1 *pointers;

static void global(void *data, struct wl_registry *registry, uint32_t name, const char *interface, uint32_t version) {
    (void)data;
    (void)version;
    if (!strcmp(interface, "wl_seat"))
        seat = wl_registry_bind(registry, name, &wl_seat_interface, 1);
    else if (!strcmp(interface, "zwp_virtual_keyboard_manager_v1"))
        keyboards = wl_registry_bind(registry, name, &zwp_virtual_keyboard_manager_v1_interface, 1);
    else if (!strcmp(interface, "zwlr_virtual_pointer_manager_v1"))
        pointers = wl_registry_bind(registry, name, &zwlr_virtual_pointer_manager_v1_interface, 1);
}

static void removed(void *data, struct wl_registry *registry, uint32_t name) {
    (void)data;
    (void)registry;
    (void)name;
}

static int keymap(struct zwp_virtual_keyboard_v1 *keyboard) {
    struct xkb_context *context = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    if (!context) return -1;
    struct xkb_rule_names rules = { .layout = "us" };
    struct xkb_keymap *map = xkb_keymap_new_from_names(context, &rules, XKB_KEYMAP_COMPILE_NO_FLAGS);
    char *text = map ? xkb_keymap_get_as_string(map, XKB_KEYMAP_FORMAT_TEXT_V1) : NULL;
    FILE *file = text ? tmpfile() : NULL;
    int result = -1;
    if (file) {
        const size_t size = strlen(text) + 1;
        if (fwrite(text, 1, size, file) == size && !fflush(file)) {
            zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fileno(file), size);
            result = 0;
        }
        fclose(file);
    }
    free(text);
    xkb_keymap_unref(map);
    xkb_context_unref(context);
    return result;
}

static uint32_t milliseconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000ull + now.tv_nsec / 1000000;
}

int main(void) {
    const char *root = getenv("XDG_RUNTIME_DIR"), *home = getenv("HOME");
    const char *display_name = getenv("WAYLAND_DISPLAY"), *backend = getenv("WLR_BACKENDS");
    if (!root || !home || strcmp(root, home) || !backend || strcmp(backend, "headless") ||
        !display_name || strchr(display_name, '/')) return 2;
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) return 3;
    struct wl_registry *registry = wl_display_get_registry(display);
    const struct wl_registry_listener listener = {global, removed};
    wl_registry_add_listener(registry, &listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !seat || !keyboards || !pointers) return 4;
    struct zwp_virtual_keyboard_v1 *keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(keyboards, seat);
    struct zwlr_virtual_pointer_v1 *pointer = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(pointers, seat);
    if (keymap(keyboard) || wl_display_roundtrip(display) < 0) return 5;
    puts("PRIVATE SEAT READY");
    fflush(stdout);
    char command[32];
    while (fgets(command, sizeof command, stdin)) {
        if (!strcmp(command, "ctrl-c\n")) {
            zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_LEFTCTRL, WL_KEYBOARD_KEY_STATE_PRESSED);
            zwp_virtual_keyboard_v1_modifiers(keyboard, 1u << 2, 0, 0, 0); // Control in the US keymap.
            zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_C, WL_KEYBOARD_KEY_STATE_PRESSED);
            zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_C, WL_KEYBOARD_KEY_STATE_RELEASED);
            zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_LEFTCTRL, WL_KEYBOARD_KEY_STATE_RELEASED);
            zwp_virtual_keyboard_v1_modifiers(keyboard, 0, 0, 0, 0);
            if (wl_display_roundtrip(display) < 0) return 8;
            continue;
        }
        if (strcmp(command, "click-shift\n")) return 6;
        zwlr_virtual_pointer_v1_motion_absolute(pointer, milliseconds(), 500, 500, 1000, 1000);
        zwlr_virtual_pointer_v1_frame(pointer);
        if (wl_display_roundtrip(display) < 0) return 7;
        zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_LEFTSHIFT, WL_KEYBOARD_KEY_STATE_PRESSED);
        zwlr_virtual_pointer_v1_button(pointer, milliseconds(), BTN_LEFT, WL_POINTER_BUTTON_STATE_PRESSED);
        zwlr_virtual_pointer_v1_frame(pointer);
        zwlr_virtual_pointer_v1_button(pointer, milliseconds(), BTN_LEFT, WL_POINTER_BUTTON_STATE_RELEASED);
        zwlr_virtual_pointer_v1_frame(pointer);
        zwp_virtual_keyboard_v1_key(keyboard, milliseconds(), KEY_LEFTSHIFT, WL_KEYBOARD_KEY_STATE_RELEASED);
        if (wl_display_roundtrip(display) < 0) return 8;
    }
    zwlr_virtual_pointer_v1_destroy(pointer);
    zwp_virtual_keyboard_v1_destroy(keyboard);
    wl_display_roundtrip(display);
    wl_display_disconnect(display);
    return 0;
}
