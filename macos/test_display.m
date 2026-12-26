#import "MacDisplay.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Exercise the capture-to-encoder handoff without starting ScreenCaptureKit.
@interface SFMacDisplay (Offline)
- (void)submitImage:(CVPixelBufferRef)image window:(BOOL)window;
- (void)refreshWindowAt:(uint64_t)now;
@end

static void submit(SFMacDisplay *display, BOOL window, size_t width, size_t height, uint8_t y, uint8_t cb, uint8_t cr) {
    CVPixelBufferRef image;
    if (CVPixelBufferCreate(NULL, width, height, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
                            NULL, &image) || CVPixelBufferLockBaseAddress(image, 0)) {
        fprintf(stderr, "Cannot create test frame\n");
        exit(1);
    }
    memset(CVPixelBufferGetBaseAddressOfPlane(image, 0), y,
           CVPixelBufferGetHeightOfPlane(image, 0) * CVPixelBufferGetBytesPerRowOfPlane(image, 0));
    uint8_t *uv = CVPixelBufferGetBaseAddressOfPlane(image, 1);
    size_t size = CVPixelBufferGetHeightOfPlane(image, 1) * CVPixelBufferGetBytesPerRowOfPlane(image, 1);
    for (size_t i = 0; i < size; i += 2) {
        uv[i] = cb;
        uv[i + 1] = cr;
    }
    CVPixelBufferUnlockBaseAddress(image, 0);
    [display submitImage:image window:window];
    CVPixelBufferRelease(image);
}

static void awaitSignal(dispatch_semaphore_t signal) {
    if (dispatch_semaphore_wait(signal, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC))) {
        fprintf(stderr, "Display encoder stalled on a static screen\n");
        exit(1);
    }
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        BOOL resize = argc == 2 && !strcmp(argv[1], "--resize");
        dispatch_semaphore_t written = dispatch_semaphore_create(0);
        dispatch_semaphore_t resume = dispatch_semaphore_create(0);
        __block int frames = 0;
        SFMacDisplay *display = [[SFMacDisplay alloc] initWithOutput:^BOOL(NSData *packet) {
            if (fwrite(packet.bytes, 1, packet.length, stdout) != packet.length || fflush(stdout)) return NO;
            dispatch_semaphore_signal(written);
            if (++frames == 1) awaitSignal(resume);
            return YES;
        } failure:^(NSString *message) {
            fprintf(stderr, "%s\n", message.UTF8String);
            exit(1);
        }];
        submit(display, resize, 640, 480, 81, 90, 240);  // Red must arrive without a second frame.
        awaitSignal(written);
        submit(display, resize, 640, 480, 41, 240, 110); // Blue superseded while the writer is blocked.
        submit(display, resize, 640, 480, 145, 54, 34);  // Green must arrive without any further updates.
        dispatch_semaphore_signal(resume);
        awaitSignal(written);
        if (resize) {
            submit(display, YES, 478, 322, 41, 240, 110);
            awaitSignal(written);
            [display refreshWindowAt:UINT64_MAX];
            awaitSignal(written);
            submit(display, YES, 640, 480, 81, 90, 240);
            awaitSignal(written);
        }
        [display stop];
    }
    return 0;
}
