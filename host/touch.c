// Android sends 7-byte records: action, x, y and signed wheel steps (big endian).
#include <errno.h>
#include <poll.h>
#include <unistd.h>
#include <linux/input-event-codes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include "virtual-pointer.h"

static const char *target;
static struct wl_output *output;
static struct zwlr_virtual_pointer_manager_v1 *manager;

static void name(void *data, struct wl_output *o, const char *s) {
    if (!strcmp(s, target)) output = o;
}
static void geometry(void *d,struct wl_output *o,int32_t x,int32_t y,int32_t w,int32_t h,
                     int32_t sub,const char *make,const char *model,int32_t transform) {}
static void mode(void *d,struct wl_output *o,uint32_t flags,int32_t w,int32_t h,int32_t hz) {}
static void done(void *d,struct wl_output *o) {}
static void scale(void *d,struct wl_output *o,int32_t factor) {}
static void description(void *d,struct wl_output *o,const char *s) {}
static const struct wl_output_listener outputs = {geometry,mode,done,scale,name,description};
static void global(void *d,struct wl_registry *r,uint32_t id,const char *iface,uint32_t ver) {
    if (!strcmp(iface,"wl_output") && ver >= 4) {
        struct wl_output *o = wl_registry_bind(r,id,&wl_output_interface,4);
        wl_output_add_listener(o,&outputs,NULL);
    } else if (!strcmp(iface,"zwlr_virtual_pointer_manager_v1") && ver >= 2) {
        manager = wl_registry_bind(r,id,&zwlr_virtual_pointer_manager_v1_interface,2);
    }
}
static void removed(void *d,struct wl_registry *r,uint32_t id) {}
static const struct wl_registry_listener registry = {global,removed};
static uint32_t milliseconds(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return t.tv_sec * 1000ULL + t.tv_nsec / 1000000;
}
static int word(const uint8_t *p) { return p[0] * 256 + p[1]; }
static uint32_t unpad(int value, double fraction) {
    double mapped = (value - 32767.5 * (1 - fraction)) / fraction;
    return mapped <= 0 ? 0 : mapped >= 65534 ? 65534 : (uint32_t)mapped;
}
static int read_record(uint8_t *data, size_t length) {
    while (length) {
        ssize_t n = read(STDIN_FILENO, data, length);
        if (n > 0) { data += n; length -= n; continue; }
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd fd = {.fd = STDIN_FILENO, .events = POLLIN};
            if (poll(&fd, 1, -1) >= 0 || errno == EINTR) continue;
        }
        return 0;
    }
    return 1;
}
int main(int argc,char **argv) {
    if (argc != 4 && argc != 5) return 2;
    target = argv[1];
    double fx = atof(argv[2]), fy = atof(argv[3]);
    if (!(fx > 0 && fx <= 1 && fy > 0 && fy <= 1)) return 2;
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) return 1;
    struct wl_registry *r = wl_display_get_registry(display);
    wl_registry_add_listener(r,&registry,NULL);
    if (wl_display_roundtrip(display)<0 || wl_display_roundtrip(display)<0 || !manager || !output) {
        fprintf(stderr,"Touch needs virtual pointer v2 and output %s\n",target);
        return 1;
    }
    struct zwlr_virtual_pointer_v1 *p =
        zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(manager,NULL,output);
    int apps = argc == 5 && !strcmp(argv[4], "apps");
    int spatial = argc == 5 && !strcmp(argv[4], "spatial");
    int vision = spatial || (argc == 5 && !strcmp(argv[4], "vision"));
    int pressed = 0, right = 0;
    uint8_t msg[7];
    while (read_record(msg,sizeof msg)) {
        int action=msg[0], x=word(msg+1), y=word(msg+3);
        int steps=(int16_t)word(msg+5);
        uint32_t now=milliseconds();
        if (argc == 5 && (action == 5 || action == 6)) {
            if (apps && action == 5 && steps == 3) puts("apps 7");
            else if (action == 5 && steps == 2) printf("window %d %d\n", x, y);
            else if (action == 5) printf("resolution %d\n", steps);
            else printf("metrics %d %d %d\n", x, y, word(msg+5));
            if (apps && action == 5 && steps == 3 && fwrite(msg,1,sizeof msg,stdout) != sizeof msg) break;
            fflush(stdout);
            continue;
        }
        if (vision && (action == 12 || action == 13)) {
            // Preserve the exact token bytes. This is not a pointer event.
            if (fputs("feedback\n",stdout) == EOF || fwrite(msg,1,sizeof msg,stdout) != sizeof msg || fflush(stdout)) break;
            continue;
        }
        if ((spatial && (action == 14 || action == 15)) || (apps && action == 16)) {
            unsigned n = word(msg+5);
            uint8_t data[4096];
            if (!n || n > sizeof data || (action == 15 && n != 7) || !read_record(data, n)) break;
            printf("%s %u\n", apps ? "apps" : "workspace", n + 7);
            if (fwrite(msg,1,7,stdout) != 7 || fwrite(data,1,n,stdout) != n || fflush(stdout)) break;
            continue;
        }
        if (vision && action == 11) {
            unsigned n = word(msg+5);
            uint8_t text[UINT16_MAX];
            if (msg[1] < 1 || msg[1] > 5 || (n > 0) != (msg[1] == 1 || msg[1] == 5)) break;
            if (!read_record(text,n)) break;
            printf("clipboard %u %u\n", msg[1], n);
            if (fwrite(text,1,n,stdout) != n || fflush(stdout)) break;
            continue;
        }
        if (vision && action == 7) {
            printf("pointer %d\n", steps);
            fflush(stdout);
            continue;
        }
        if (action > 4 && !(vision && action >= 8 && action <= 10)) break;
        if (action != 4) {
            int outside = abs(x-32767)*2 > 65535*fx+1 || abs(y-32767)*2 > 65535*fy+1;
            if (outside && !pressed && !right) continue;
            zwlr_virtual_pointer_v1_motion_absolute(p,now,unpad(x,fx),unpad(y,fy),65535,65535);
            zwlr_virtual_pointer_v1_frame(p);
        }
        if (action == 1 && !pressed) {
            zwlr_virtual_pointer_v1_button(p,now,BTN_LEFT,WL_POINTER_BUTTON_STATE_PRESSED);
            pressed=1;
        } else if ((action == 2 || action == 4) && pressed) {
            zwlr_virtual_pointer_v1_button(p,now,BTN_LEFT,WL_POINTER_BUTTON_STATE_RELEASED);
            pressed=0;
        } else if (action == 8 && !right) {
            zwlr_virtual_pointer_v1_button(p,now,BTN_RIGHT,WL_POINTER_BUTTON_STATE_PRESSED);
            right=1;
        } else if ((action == 3 || action == 10) && steps) {
            zwlr_virtual_pointer_v1_axis_source(p,WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(p,now,action==3 ? WL_POINTER_AXIS_VERTICAL_SCROLL : WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                wl_fixed_from_int(steps*10),steps);
        }
        if ((action == 9 || action == 4) && right) {
            zwlr_virtual_pointer_v1_button(p,now,BTN_RIGHT,WL_POINTER_BUTTON_STATE_RELEASED);
            right=0;
        }
        zwlr_virtual_pointer_v1_frame(p);
        if (wl_display_roundtrip(display)<0) break;
    }
    if (right) {
        zwlr_virtual_pointer_v1_button(p,milliseconds(),BTN_RIGHT,WL_POINTER_BUTTON_STATE_RELEASED);
        zwlr_virtual_pointer_v1_frame(p);
    }
    if (pressed) {
        zwlr_virtual_pointer_v1_button(p,milliseconds(),BTN_LEFT,WL_POINTER_BUTTON_STATE_RELEASED);
        zwlr_virtual_pointer_v1_frame(p);
    }
    zwlr_virtual_pointer_v1_destroy(p);
    wl_display_roundtrip(display);
    wl_display_disconnect(display);
    return 0;
}
