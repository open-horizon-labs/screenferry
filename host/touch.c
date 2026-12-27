// 7-byte records: action, x (or evdev key), y and signed wheel steps (big endian).
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <unistd.h>
#include <linux/input-event-codes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>
#include "virtual-pointer.h"
#ifdef SCREENFERRY_RECEIVER
#include "receiver_keyboard.h"
#endif

static int receiver, seat_only;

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
#ifdef SCREENFERRY_RECEIVER
    else if (receiver || seat_only) keyboard_global(r, id, iface);
#endif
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
static void button(struct zwlr_virtual_pointer_v1 *p, uint32_t now, uint32_t code,
                   int *held, int down) {
    if (*held == down) return;
    zwlr_virtual_pointer_v1_button(p,now,code,
        down ? WL_POINTER_BUTTON_STATE_PRESSED : WL_POINTER_BUTTON_STATE_RELEASED);
    *held = down;
}
int main(int argc,char **argv) {
    if (argc < 4 || argc > 6) return 2;
    int scoped = argc == 6 && !strcmp(argv[4], "reports");
    int reports_only = argc == 5 && !strcmp(argv[4], "reports-only");
    int fleet_spatial = argc == 6 && !strcmp(argv[4], "fleet-spatial");
    seat_only = argc == 6 && !strcmp(argv[4], "seat");
    if (argc == 6 && !scoped && !seat_only && !fleet_spatial) return 2;
    int channel = scoped || fleet_spatial ? atoi(argv[5]) : -1;
    if ((scoped || fleet_spatial) && (channel < 3 || prctl(PR_SET_PDEATHSIG, SIGTERM) || getppid() == 1)) return 2;
    target = argv[1];
    const int native_text = argc == 5 && !strcmp(argv[4], "receiver-text");
    receiver = native_text || (argc == 5 && !strcmp(argv[4], "receiver"));
#ifndef SCREENFERRY_RECEIVER
    if (receiver || seat_only) {
        fprintf(stderr,"Receiver input requires building with xkbcommon and virtual keyboard support\n");
        return 1;
    }
#endif
    double fx = atof(argv[2]), fy = atof(argv[3]);
    if (!(fx > 0 && fx <= 1 && fy > 0 && fy <= 1)) return 2;
    struct wl_display *display = NULL;
    struct zwlr_virtual_pointer_v1 *p = NULL;
    if (!scoped && !reports_only && !fleet_spatial) {
        // A headless compositor may have no seat devices. Only accept a
        // preconnected, credential-checked Wayland socket for that mode.
        if (seat_only && !getenv("WAYLAND_SOCKET")) return 2;
        display = wl_display_connect(NULL);
        if (!display) return 1;
        struct wl_registry *r = wl_display_get_registry(display);
        wl_registry_add_listener(r,&registry,NULL);
        if (wl_display_roundtrip(display)<0 || wl_display_roundtrip(display)<0 || !manager || !output) {
            fprintf(stderr,"Touch needs virtual pointer v2 and output %s\n",target);
            return 1;
        }
        struct wl_seat *pointer_seat = NULL;
#ifdef SCREENFERRY_RECEIVER
        if (receiver || seat_only) {
            int devices = seat_only ? atoi(argv[5]) : 3;
            if (!seat || ((devices & 1) && !keyboard_start())) {
                fprintf(stderr,"Input needs a Wayland seat, virtual keyboard v1 and an XKB keymap\n");
                return 1;
            }
            pointer_seat = seat;
            if (seat_only) {
                // Supply missing seat capabilities, never synthesize events.
                // The plugin alone routes input to a verified surface.
                if (devices & 2)
                    zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(manager,seat,output);
                if (wl_display_roundtrip(display) < 0 || write(1,"Y",1) != 1) return 1;
                struct pollfd fds[] = {{0,POLLIN,0},{wl_display_get_fd(display),POLLIN,0}};
                while (poll(fds,2,-1) > 0 && !fds[0].revents && wl_display_dispatch(display) >= 0) {}
                wl_display_disconnect(display);
                return 0;
            }
            if (wl_display_roundtrip(display) < 0) return 1;
        }
#endif
        p = zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(manager,pointer_seat,output);
        if (native_text && (!p || wl_display_roundtrip(display)<0 || write(1,"Y",1)!=1)) return 1;
    }
    int apps = argc == 5 && !strcmp(argv[4], "apps");
    int spatial = argc == 5 && !strcmp(argv[4], "spatial");
    int vision = spatial || (argc == 5 && !strcmp(argv[4], "vision"));
    int pressed = 0, right = 0, middle = 0;
    uint8_t msg[7];
    while (read_record(msg,sizeof msg)) {
        int action=msg[0], x=word(msg+1), y=word(msg+3);
        int steps=(int16_t)word(msg+5);
        uint32_t now=milliseconds();
#ifdef SCREENFERRY_RECEIVER
        if (native_text && action == SF_TEXT_COMMIT) {
            uint8_t text[SF_TEXT_LIMIT];
            if (x || y || steps < 1 || steps > SF_TEXT_LIMIT || !read_record(text, steps) ||
                !keyboard_commit(now, text, steps) || wl_display_roundtrip(display)<0) break;
            continue;
        }
        if (receiver && (action == 17 || action == 18)) {
            if (y || steps) break;
            keyboard_event(now, x, action == 17);
            if (wl_display_roundtrip(display)<0) break;
            continue;
        }
#endif
        // No desktop pointer, clipboard or reconfigure path. Unknown records
        // can have a variable body; never parse that body as more commands.
        if (fleet_spatial) {
            struct pollfd lease = {channel, POLLIN, 0};
            if (poll(&lease, 1, 0) != 0) break;
            if (action == 4) continue;
            if (action != 6 && action != 12 && action != 13 && action != 14 && action != 15
                && (action != 5 || steps || x || y)) break;
        }
        if (!receiver && argc >= 5 && (action == 5 || action == 6)) {
            if (apps && action == 5 && steps == 3) puts("apps 7");
            else if (action == 5 && steps == 2) printf("window %d %d\n", x, y);
            else if (action == 5) printf("resolution %d\n", steps);
            else printf("metrics %d %d %d\n", x, y, word(msg+5));
            if (apps && action == 5 && steps == 3 && fwrite(msg,1,sizeof msg,stdout) != sizeof msg) break;
            fflush(stdout);
            continue;
        }
        // Delivery timing only paces this viewer's video. It is not input, so it
        // leaves before the view-only and scoped filters and never reaches a seat.
        if (!receiver && argc >= 5 && (action == 12 || action == 13)) {
            // Preserve the exact token bytes. This is not a pointer event.
            if (fputs("feedback\n",stdout) == EOF || fwrite(msg,1,sizeof msg,stdout) != sizeof msg || fflush(stdout)) break;
            continue;
        }
        if (reports_only) continue;
        if (scoped) {
            // Forward only on this generation's private channel. Never fall
            // back to the seat when revoked, congested or malformed.
            if (action == 17 || action == 18) {
                if (x || y || steps < 4 || steps > 231) break;
            } else if (action == 19 || action == 4) {
                if (action == 19 && (x || y || steps < 0 || steps > 5)) break;
                pressed = right = 0;
            } else if (action <= 3 || (action >= 8 && action <= 10)) {
                int outside = abs(x-32767)*2 > 65535*fx+1 || abs(y-32767)*2 > 65535*fy+1;
                if (outside && !pressed && !right) continue;
                x = unpad(x,fx); y = unpad(y,fy);
                msg[1] = x >> 8; msg[2] = x; msg[3] = y >> 8; msg[4] = y;
                if (action == 1 || action == 2) pressed = action == 1;
                if (action == 8 || action == 9) right = action == 8;
            } else break;
            if (send(channel,msg,sizeof msg,MSG_NOSIGNAL | MSG_DONTWAIT) != sizeof msg) break;
            continue;
        }
        if (((spatial || fleet_spatial) && (action == 14 || action == 15)) || (apps && action == 16)) {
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
        if (action > 4 && !((vision || receiver) && action >= 8 && action <= 10)
                       && !(receiver && (action == 19 || action == 20))) break;
        if (action != 4) {
            if (receiver && ((action == 2 && !pressed) || (action == 9 && !right) ||
                             (action == 20 && !middle))) continue;
            int outside = abs(x-32767)*2 > 65535*fx+1 || abs(y-32767)*2 > 65535*fy+1;
            if (outside && !pressed && !right && !middle) continue;
            zwlr_virtual_pointer_v1_motion_absolute(p,now,unpad(x,fx),unpad(y,fy),65535,65535);
            zwlr_virtual_pointer_v1_frame(p);
        }
        if (action == 1 || action == 2 || action == 4)
            button(p,now,BTN_LEFT,&pressed,action == 1);
        if (action == 8 || action == 9 || action == 4)
            button(p,now,BTN_RIGHT,&right,action == 8);
        if (action == 19 || action == 20 || action == 4)
            button(p,now,BTN_MIDDLE,&middle,action == 19);
        if ((action == 3 || action == 10) && steps) {
            zwlr_virtual_pointer_v1_axis_source(p,WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(p,now,action==3 ? WL_POINTER_AXIS_VERTICAL_SCROLL : WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                wl_fixed_from_int(steps*10),steps);
        }
        zwlr_virtual_pointer_v1_frame(p);
#ifdef SCREENFERRY_RECEIVER
        if (receiver && action == 4) keyboard_release(now);
#endif
        if (wl_display_roundtrip(display)<0) break;
    }
    if (reports_only || fleet_spatial) return 0;
    if (scoped) {
        // Revoke the sender's copy immediately on truncated input, too.
        shutdown(channel,SHUT_WR);
        close(channel);
        return 0;
    }
    uint32_t now = milliseconds();
    if (pressed || right || middle) {
        button(p,now,BTN_RIGHT,&right,0);
        button(p,now,BTN_LEFT,&pressed,0);
        button(p,now,BTN_MIDDLE,&middle,0);
        zwlr_virtual_pointer_v1_frame(p);
    }
#ifdef SCREENFERRY_RECEIVER
    if (receiver) keyboard_stop(now);
#endif
    zwlr_virtual_pointer_v1_destroy(p);
    wl_display_roundtrip(display);
    wl_display_disconnect(display);
    return 0;
}
