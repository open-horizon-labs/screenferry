// The bridge is the other end of this process's private SOCK_SEQPACKET.
// Do not open the keyboard while Linux owns focus. Exit releases all grabs.
#include <errno.h>
#include <fcntl.h>
#include <libinput.h>
#include <linux/input.h>
#include <math.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static int grab(const char *path, int flags, void *unused) {
    int fd=open(path,(flags & ~O_ACCMODE)|O_RDONLY|O_CLOEXEC);
    if (fd<0) return -errno;
    // A handoff in the middle of a chord could strand a modifier on either end.
    unsigned char down[(KEY_CNT+7)/8]={0};
    if (ioctl(fd,EVIOCGRAB,1)<0 || ioctl(fd,EVIOCGKEY(sizeof down),down)<0) {
        int error=errno; close(fd); return -error;
    }
    for (size_t i=0; i<sizeof down; i++) if (down[i]) { close(fd); return -EBUSY; }
    return fd;
}
static void release(int fd, void *unused) { close(fd); }
static const struct libinput_interface interface={grab,release};

// USB keyboard usage IDs, indexed by Linux physical key (not the configured layout).
static const uint8_t usage[KEY_CNT]={
    [KEY_ESC]=41,30,31,32,33,34,35,36,37,38,39,45,46,42,43,
    [KEY_Q]=20,26,8,21,23,28,24,12,18,19,47,48,40,224,
    [KEY_A]=4,22,7,9,10,11,13,14,15,51,52,53,225,49,
    [KEY_Z]=29,27,6,25,5,17,16,54,55,56,229,85,226,44,57,
    [KEY_F1]=58,59,60,61,62,63,64,65,66,67, [KEY_F11]=68,69,
    [KEY_102ND]=100,[KEY_KPENTER]=88,[KEY_RIGHTCTRL]=228,[KEY_RIGHTALT]=230,
    [KEY_LEFTMETA]=227,[KEY_RIGHTMETA]=231,[KEY_HOME]=74,[KEY_END]=77,
    [KEY_INSERT]=73,[KEY_DELETE]=76,[KEY_PAGEUP]=75,[KEY_PAGEDOWN]=78,
    [KEY_RIGHT]=79,[KEY_LEFT]=80,[KEY_DOWN]=81,[KEY_UP]=82,
};
static uint8_t keys[10]={0xa1,1};
static uint8_t buttons;
static double dx,dy,wheel,pan;

static void report(const void *data,size_t size) {
    if (send(STDOUT_FILENO,data,size,MSG_NOSIGNAL|MSG_DONTWAIT)!=(ssize_t)size) exit(1);
}
static void key(unsigned code,bool pressed) {
    uint8_t id=code<KEY_CNT ? usage[code] : 0;
    if (!id) return;
    if (pressed && id==41 && (keys[2]&0x11) && (keys[2]&0x44)) exit(0);
    if (id>=224) {
        unsigned bit=1u<<(id-224);
        if (pressed) keys[2]|=bit; else keys[2]&=~bit;
    } else {
        uint8_t *slot=memchr(keys+4,pressed ? 0 : id,6);
        if (!slot) return;
        *slot=pressed ? id : 0;
    }
    report(keys,sizeof keys);
}
static int step(double *value) {
    int delta=(int)fmax(-127,fmin(127,*value));
    *value-=delta;
    return delta;
}
static void motion(bool click) {
    while (click || fabs(dx)>=1 || fabs(dy)>=1 || fabs(wheel)>=1 || fabs(pan)>=1) {
        uint8_t packet[]={0xa1,2,buttons,step(&dx),step(&dy),step(&wheel),step(&pan)};
        report(packet,sizeof packet);
        click=false;
    }
}
static bool outside;
static struct libinput_device *keyboard;
static const char *keyboard_path;
static void focus(struct libinput *ctx,bool remote) {
    if (remote == !!keyboard) return;
    if (remote) {
        keyboard=libinput_path_add_device(ctx,keyboard_path);
        if (!keyboard) { fprintf(stderr,"Cannot take keyboard. Release held keys before switching.\n"); exit(1); }
    } else {
        memset(keys+2,0,8); report(keys,sizeof keys);
        struct libinput_device *old=keyboard; keyboard=NULL;
        libinput_path_remove_device(old);
    }
    report(remote ? "V" : "L",1);
}
static void handle(struct libinput *ctx,struct libinput_event *event,struct libinput_device *pad) {
    enum libinput_event_type type=libinput_event_get_type(event);
    struct libinput_device *device=libinput_event_get_device(event);
    if (type==LIBINPUT_EVENT_DEVICE_REMOVED && (device==pad || device==keyboard)) exit(1);
    if (type==LIBINPUT_EVENT_KEYBOARD_KEY && device==keyboard) {
        struct libinput_event_keyboard *k=libinput_event_get_keyboard_event(event);
        key(libinput_event_keyboard_get_key(k),libinput_event_keyboard_get_key_state(k)==LIBINPUT_KEY_STATE_PRESSED);
    }
    if (type==LIBINPUT_EVENT_GESTURE_SWIPE_BEGIN &&
        libinput_event_gesture_get_finger_count(libinput_event_get_gesture_event(event))>=4) exit(0);
    if (type!=LIBINPUT_EVENT_POINTER_MOTION && type!=LIBINPUT_EVENT_POINTER_BUTTON &&
        type!=LIBINPUT_EVENT_POINTER_SCROLL_FINGER) return;
    struct libinput_event_pointer *p=libinput_event_get_pointer_event(event);
    if (type==LIBINPUT_EVENT_POINTER_MOTION) {
        dx+=libinput_event_pointer_get_dx(p); dy+=libinput_event_pointer_get_dy(p);
    } else if (type==LIBINPUT_EVENT_POINTER_BUTTON) {
        unsigned button=libinput_event_pointer_get_button(p);
        if (button<BTN_LEFT || button>BTN_MIDDLE) return;
        if (libinput_event_pointer_get_button_state(p)==LIBINPUT_BUTTON_STATE_PRESSED) {
            if (outside) focus(ctx,true);
            buttons|=1u<<(button-BTN_LEFT);
        } else buttons&=~(1u<<(button-BTN_LEFT));
    } else {
        if (libinput_event_pointer_has_axis(p,LIBINPUT_POINTER_AXIS_SCROLL_VERTICAL))
            wheel-=libinput_event_pointer_get_scroll_value(p,LIBINPUT_POINTER_AXIS_SCROLL_VERTICAL)/10;
        if (libinput_event_pointer_has_axis(p,LIBINPUT_POINTER_AXIS_SCROLL_HORIZONTAL))
            pan+=libinput_event_pointer_get_scroll_value(p,LIBINPUT_POINTER_AXIS_SCROLL_HORIZONTAL)/10;
    }
    motion(type==LIBINPUT_EVENT_POINTER_BUTTON);
}
static int64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return (int64_t)t.tv_sec*1000+t.tv_nsec/1000000;
}
int main(int argc,char **argv) {
    if (argc!=3 || geteuid()==0) return 2;
    keyboard_path=argv[1];
    struct libinput *ctx=libinput_path_create_context(&interface,NULL);
    if (!ctx) return 1;
    // Wait for the bridge to authorize the session before taking any input.
    char mode;
    if (recv(STDIN_FILENO,&mode,1,0)!=1 || (mode!='V' && mode!='L')) return 1;
    struct libinput_device *pad=libinput_path_add_device(ctx,argv[2]);
    if (!pad) return 1;
    libinput_device_config_tap_set_enabled(pad,LIBINPUT_CONFIG_TAP_ENABLED);
    libinput_device_config_click_set_method(pad,LIBINPUT_CONFIG_CLICK_METHOD_CLICKFINGER);
    if (mode=='V') focus(ctx,true);
    else report("L",1);
    struct pollfd fds[]={{STDIN_FILENO,POLLIN,0},{libinput_get_fd(ctx),POLLIN,0}};
    int64_t deadline=now_ms()+2000;
    while (poll(fds,2,1000)>=0 && now_ms()<deadline) {
        if ((fds[0].revents|fds[1].revents)&(POLLHUP|POLLERR|POLLNVAL)) break;
        if (fds[0].revents&POLLIN) {
            if (recv(STDIN_FILENO,&mode,1,0)!=1) break;
            deadline=now_ms()+2000;
            if (mode=='O') outside=true;
            else if (mode=='L' || mode=='V') { outside=mode=='V'; focus(ctx,mode=='V'); }
            else if (mode!='.') break;
        }
        if (libinput_dispatch(ctx)<0) break;
        struct libinput_event *event;
        while ((event=libinput_get_event(ctx))) {
            handle(ctx,event,pad);
            libinput_event_destroy(event);
        }
    }
    libinput_unref(ctx);
    return 0;
}
