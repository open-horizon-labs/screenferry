#pragma once

#include <sys/mman.h>
#include <xkbcommon/xkbcommon.h>
#include "virtual-keyboard.h"

static struct wl_seat *seat;
static struct zwp_virtual_keyboard_manager_v1 *keyboard_manager;
static struct zwp_virtual_keyboard_v1 *keyboard;
static struct xkb_state *key_state;
static uint16_t held[KEY_CNT];
static unsigned held_count;

static void keyboard_global(struct wl_registry *r, uint32_t id, const char *iface) {
    if (!seat && !strcmp(iface, "wl_seat"))
        seat = wl_registry_bind(r, id, &wl_seat_interface, 1);
    else if (!strcmp(iface, "zwp_virtual_keyboard_manager_v1"))
        keyboard_manager = wl_registry_bind(r, id, &zwp_virtual_keyboard_manager_v1_interface, 1);
}

static int keyboard_start(void) {
    if (!seat || !keyboard_manager) return 0;
    struct xkb_context *ctx = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    if (!ctx) return 0;
    struct xkb_keymap *map = xkb_keymap_new_from_names(ctx, NULL, XKB_KEYMAP_COMPILE_NO_FLAGS);
    xkb_context_unref(ctx);
    if (!map) return 0;
    key_state = xkb_state_new(map);
    char *text = xkb_keymap_get_as_string(map, XKB_KEYMAP_FORMAT_TEXT_V1);
    xkb_keymap_unref(map);
    if (key_state && text) {
        size_t size = strlen(text) + 1;
        int fd = memfd_create("screenferry-keymap", MFD_CLOEXEC);
        if (fd >= 0) {
            if (write(fd, text, size) == (ssize_t)size && lseek(fd, 0, SEEK_SET) == 0) {
                keyboard = zwp_virtual_keyboard_manager_v1_create_virtual_keyboard(keyboard_manager, seat);
                if (keyboard)
                    zwp_virtual_keyboard_v1_keymap(keyboard, WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1, fd, size);
            }
            close(fd);
        }
    }
    free(text);
    if (!keyboard) xkb_state_unref(key_state);
    return keyboard != NULL;
}

static void keyboard_send(uint32_t now, uint16_t code, int down) {
    zwp_virtual_keyboard_v1_key(keyboard, now, code,
        down ? WL_KEYBOARD_KEY_STATE_PRESSED : WL_KEYBOARD_KEY_STATE_RELEASED);
    // Wayland uses evdev codes directly; only XKB has the historical offset.
    if (xkb_state_update_key(key_state, code + 8, down ? XKB_KEY_DOWN : XKB_KEY_UP))
        zwp_virtual_keyboard_v1_modifiers(keyboard,
            xkb_state_serialize_mods(key_state, XKB_STATE_MODS_DEPRESSED),
            xkb_state_serialize_mods(key_state, XKB_STATE_MODS_LATCHED),
            xkb_state_serialize_mods(key_state, XKB_STATE_MODS_LOCKED),
            xkb_state_serialize_layout(key_state, XKB_STATE_LAYOUT_EFFECTIVE));
}

static void keyboard_event(uint32_t now, uint16_t code, int down) {
    if (!code || code > KEY_MAX) return;
    unsigned i = 0;
    while (i < held_count && held[i] != code) ++i;
    if (down) {
        if (i < held_count) return; // The destination handles repeat.
        held[held_count++] = code;
    } else {
        if (i == held_count) return; // Late release after focus loss.
        --held_count;
        memmove(held + i, held + i + 1, (held_count - i) * sizeof(*held));
    }
    keyboard_send(now, code, down);
}

static void keyboard_release(uint32_t now) {
    // Unwind chords before releasing their modifiers.
    while (held_count) keyboard_send(now, held[--held_count], 0);
    xkb_state_update_mask(key_state, 0, 0, 0, 0, 0, 0);
    zwp_virtual_keyboard_v1_modifiers(keyboard, 0, 0, 0, 0);
}

static void keyboard_stop(uint32_t now) {
    keyboard_release(now);
    zwp_virtual_keyboard_v1_destroy(keyboard);
    xkb_state_unref(key_state);
}
