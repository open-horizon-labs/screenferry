#import "MacDisplay.h"
#import "MacWindow.h"
#import "../ipados/AppleMediaCore.h"
#import <VideoToolbox/VideoToolbox.h>
#include <time.h>

enum { MaxPacket = 8 * 1024 * 1024, MaxParameters = 4096, FrameRate = 30 };

// A fleet P record must start with a non-IDR slice. Skip optional leading
// AVCC metadata before converting, without scanning or copying slice data.
static size_t sliceOffset(const uint8_t *src, size_t size, unsigned width) {
    if (width != 1 && width != 2 && width != 4) return size;
    size_t offset = 0;
    while (size - offset > width) {
        const uint8_t *p = src + offset;
        unsigned type = p[width] & 31;
        if (type == 1 || type == 5) return offset;
        if (type != 6 && type != 7 && type != 8 && type != 9 && type != 12) break;
        uint32_t n = 0;
        for (unsigned i = 0; i < width; ++i) n = (n << 8) | p[i];
        if (!n || n > size - offset - width) break;
        offset += width + n;
    }
    return size;
}

// One access unit per record. The first write also carries the display header.
static NSData *displayPacket(CMSampleBufferRef sample, BOOL first, BOOL keyframe, uint64_t stamp) {
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
    CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sample);
    if (!format || !block || CMSampleBufferGetNumSamples(sample) != 1) return nil;
    size_t size = CMBlockBufferGetDataLength(block), sets = 0;
    int width = 0;
    if (!size || size > MaxPacket || CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            format, 0, NULL, NULL, &sets, &width)) return nil;

    char *src = NULL;
    __attribute__((objc_precise_lifetime)) NSMutableData *copy = nil;
    if (CMBlockBufferIsRangeContiguous(block, 0, size)) {
        if (CMBlockBufferGetDataPointer(block, 0, NULL, NULL, &src)) return nil;
    } else {
        copy = [NSMutableData dataWithLength:size];
        src = copy.mutableBytes;
        if (CMBlockBufferCopyDataBytes(block, 0, size, src)) return nil;
    }

    NSArray *attachments = (__bridge NSArray *)CMSampleBufferGetSampleAttachmentsArray(sample, false);
    BOOL sync = ![attachments.firstObject[(__bridge NSString *)kCMSampleAttachmentKey_NotSync] boolValue];
    size_t offset = sliceOffset((const uint8_t *)src, size, width);
    if (offset == size || (keyframe && !sync)) return nil;
    src += offset;
    size -= offset;
    size_t header = first ? 24 : 12;
    size_t capacity = width == 4 ? size : MIN(size * 4, (size_t)MaxPacket);
    NSMutableData *packet = [NSMutableData dataWithLength:header + capacity + (sync ? MaxParameters : 0)];
    uint8_t *bytes = packet.mutableBytes;
    size_t prefix = 0;
    if (sync) {
        unsigned seen = 0;
        for (size_t i = 0; i < sets; ++i) {
            const uint8_t *parameter;
            size_t length;
            if (CMVideoFormatDescriptionGetH264ParameterSetAtIndex(format, i, &parameter, &length, NULL, NULL) ||
                !sf_parameter(bytes + header, MaxParameters, &prefix, parameter, length, &seen)) return nil;
        }
        if (seen != 3) return nil;
    }
    bool idr;
    size_t used;
    if (!sf_annex((const uint8_t *)src, size, width, bytes + header + prefix, capacity, &used, &idr) ||
        sync != idr || prefix + used > MaxPacket) return nil;

    if (first) {
        CMVideoDimensions dims = CMVideoFormatDescriptionGetDimensions(format);
        uint16_t dimensions[] = { CFSwapInt16HostToBig(dims.width), CFSwapInt16HostToBig(dims.height) };
        memcpy(bytes, dimensions, sizeof dimensions);
        memcpy(bytes + 4, "\x3f\x80\0\0\x3f\x80\0\0", 8); // fx = fy = 1.0f
        bytes += 12;
    }
    uint32_t length = CFSwapInt32HostToBig(prefix + used);
    uint64_t timestamp = CFSwapInt64HostToBig(stamp & ((UINT64_C(1) << 48) - 1));
    memcpy(bytes, &length, 4);
    memcpy(bytes + 4, &timestamp, 8);
    packet.length = header + prefix + used;
    return packet;
}

@interface SFMacDisplay () <SCStreamOutput, SCStreamDelegate>
@end

@implementation SFMacDisplay {
    BOOL (^_output)(NSData *);
    void (^_failure)(NSString *);
    SCStream *_stream;
    SCStreamConfiguration *_windowConfiguration;
    CGFloat _scale;
    BOOL _resizing;
    CGSize _encodedSize;
    dispatch_queue_t _worker;
    VTCompressionSessionRef _encoder;
    CVPixelBufferRef _pending;
    CVPixelBufferRef _windowImage;
    uint64_t _stamp;
    BOOL _stopped;
}

- (instancetype)initWithOutput:(BOOL (^)(NSData *))output failure:(void (^)(NSString *))failure {
    if ((self = [super init])) {
        _output = [output copy];
        _failure = [failure copy];
        _worker = dispatch_queue_create("screenferry.encode", DISPATCH_QUEUE_SERIAL_WITH_AUTORELEASE_POOL);
    }
    return self;
}

- (void)fail:(NSString *)message {
    @synchronized (self) {
        if (_stopped) return;
        _stopped = YES;
    }
    _failure(message);
}

static CGSize pictureSize(CGSize size, CGFloat scale) {
    if (!(size.width > 0 && size.height > 0 && scale > 0)) return CGSizeZero;
    scale = MIN(scale, MIN(4096.0 / size.width, 2304.0 / size.height));
    return CGSizeMake((size_t)(size.width * scale) & ~(size_t)1,
                      (size_t)(size.height * scale) & ~(size_t)1);
}

- (void)start:(SCDisplay *)display {
    [self startFilter:[[SCContentFilter alloc] initWithDisplay:display excludingWindows:@[]] window:NO];
}

- (void)startWindow:(SFMacWindow *)window {
    SCContentFilter *filter = window.captureFilter;
    if (!filter) {
        [self fail:@"Mac window unavailable. Find windows again."];
        return;
    }
    [self startFilter:filter window:YES];
}

- (void)startFilter:(SCContentFilter *)filter window:(BOOL)window {
    SCStreamConfiguration *config = [SCStreamConfiguration new];
    _scale = filter.pointPixelScale;
    CGSize size = pictureSize(filter.contentRect.size, _scale);
    if (!size.width || !size.height) {
        [self fail:@"Invalid capture size"];
        return;
    }
    config.width = size.width;
    config.height = size.height;
    if (window) {
        _windowConfiguration = config;
        config.includeChildWindows = NO;
        config.ignoreShadowsSingleWindow = YES;
        config.ignoreGlobalClipSingleWindow = YES;
        // Keep normalized input aligned even during a resize, before the
        // asynchronous configuration change has reached the encoder.
        config.scalesToFit = YES;
        config.preservesAspectRatio = NO;
    }
    config.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    config.minimumFrameInterval = CMTimeMake(1, FrameRate);
    config.queueDepth = 4;
    config.showsCursor = !window;
    config.capturesAudio = NO;
    config.captureMicrophone = NO;
    _stream = [[SCStream alloc] initWithFilter:filter configuration:config delegate:self];
    dispatch_queue_t capture = dispatch_queue_create("screenferry.capture", DISPATCH_QUEUE_SERIAL);
    NSError *error = nil;
    if (![_stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:capture error:&error]) {
        [self fail:error.localizedDescription ?: @"Cannot add screen capture output"];
        return;
    }
    [_stream startCaptureWithCompletionHandler:^(NSError *error) {
        if (error) [self fail:error.localizedDescription];
    }];
}

- (void)maintainWindow:(CGSize)size {
    [self refreshWindowAt:clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / NSEC_PER_USEC];
    SCStreamConfiguration *config = _windowConfiguration;
    if (!config || _resizing) return;
    CGSize next = pictureSize(size, _scale);
    if (!next.width || !next.height) {
        [self fail:@"Invalid window size"];
        return;
    }
    if (config.width == next.width && config.height == next.height) return;
    config.width = next.width;
    config.height = next.height;
    _resizing = YES;
    [_stream updateConfiguration:config completionHandler:^(NSError *error) {
        dispatch_async(dispatch_get_main_queue(), ^{
            self->_resizing = NO;
            if (error) [self fail:error.localizedDescription];
        });
    }];
}

- (void)closeEncoder {
    if (_encoder) {
        VTCompressionSessionInvalidate(_encoder);
        CFRelease(_encoder);
        _encoder = NULL;
    }
}

- (void)stop {
    @synchronized (self) {
        _stopped = YES;
        if (_windowImage) CVPixelBufferRelease(_windowImage);
        _windowImage = NULL;
    }
    [_stream stopCaptureWithCompletionHandler:nil];
    _stream = nil;
    dispatch_async(_worker, ^{ [self closeEncoder]; });
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    (void)stream;
    [self fail:error.localizedDescription ?: @"Screen capture stopped"];
}

- (OSStatus)openEncoder:(CVPixelBufferRef)image {
    int32_t w = (int32_t)CVPixelBufferGetWidth(image), h = (int32_t)CVPixelBufferGetHeight(image);
    OSStatus status = VTCompressionSessionCreate(NULL, w, h, kCMVideoCodecType_H264, NULL, NULL,
                                                  NULL, NULL, NULL, &_encoder);
    if (status) return status;
    NSDictionary *properties = @{
        (__bridge NSString *)kVTCompressionPropertyKey_RealTime: @YES,
        (__bridge NSString *)kVTCompressionPropertyKey_AllowFrameReordering: @NO,
        (__bridge NSString *)kVTCompressionPropertyKey_ProfileLevel: (__bridge NSString *)kVTProfileLevel_H264_Baseline_AutoLevel,
        (__bridge NSString *)kVTCompressionPropertyKey_ExpectedFrameRate: @(FrameRate),
        (__bridge NSString *)kVTCompressionPropertyKey_MaxKeyFrameInterval: @(FrameRate * 2),
        (__bridge NSString *)kVTCompressionPropertyKey_AverageBitRate: @(MIN(40000000, w * h * 6))
    };
    status = VTSessionSetProperties(_encoder, (__bridge CFDictionaryRef)properties);
    return status ?: VTCompressionSessionPrepareToEncodeFrames(_encoder);
}

- (void)encodePending {
    CVPixelBufferRef image;
    uint64_t stamp;
    @synchronized (self) {
        image = _pending;
        _pending = NULL;
        stamp = _stamp;
        if (_stopped) {
            CVPixelBufferRelease(image);
            return;
        }
    }
    // A new geometry is signalled by SPS/PPS + IDR, not a second stream header.
    CGSize size = CGSizeMake(CVPixelBufferGetWidth(image), CVPixelBufferGetHeight(image));
    BOOL first = !_encoder;
    BOOL keyframe = first || !CGSizeEqualToSize(size, _encodedSize);
    if (!first && keyframe) [self closeEncoder];
    _encodedSize = size;
    OSStatus status = keyframe ? [self openEncoder:image] : noErr;
    __block OSStatus encodeStatus = noErr;
    __block NSData *packet = nil;
    if (!status) {
        NSDictionary *options = keyframe ? @{(__bridge NSString *)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES} : nil;
        status = VTCompressionSessionEncodeFrameWithOutputHandler(_encoder, image, CMTimeMake(stamp, 1000000),
            kCMTimeInvalid, (__bridge CFDictionaryRef)options, NULL,
            ^(OSStatus result, VTEncodeInfoFlags flags, CMSampleBufferRef sample) {
                encodeStatus = result;
                if (!result && !(flags & kVTEncodeInfo_FrameDropped) && sample)
                    packet = displayPacket(sample, first, keyframe, stamp);
            });
    }
    CVPixelBufferRelease(image);
    // A static screen may never produce another sample to flush the encoder.
    if (!status) status = VTCompressionSessionCompleteFrames(_encoder, kCMTimeInvalid);
    if (status || encodeStatus) {
        [self fail:[NSString stringWithFormat:@"Cannot encode H.264 display frame (%d)", (int)(status ?: encodeStatus)]];
        return;
    }
    if (!packet) {
        [self fail:@"H.264 encoder dropped a frame or returned an invalid access unit"];
        return;
    }
    @synchronized (self) {
        if (_stopped) return;
    }
    if (!_output(packet)) [self fail:@"Cannot write display stream"];
}

// Keep only the newest pending raw frame while encoding or writing stalls. Never
// drop an encoded reference or wait for another change to send the last update.
- (void)enqueueImage:(CVPixelBufferRef)image {
    if (_pending) CVPixelBufferRelease(_pending);
    else dispatch_async(_worker, ^{ [self encodePending]; });
    _pending = CVPixelBufferRetain(image);
    _stamp = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / NSEC_PER_USEC;
}

- (void)submitImage:(CVPixelBufferRef)image window:(BOOL)window {
    @synchronized (self) {
        if (_stopped) return;
        if (window) {
            if (_windowImage) CVPixelBufferRelease(_windowImage);
            _windowImage = CVPixelBufferRetain(image);
        }
        [self enqueueImage:image];
    }
}

// A static window may never produce another complete sample. Keep one raw
// surface, not an encoded delta that cannot be replayed. The same liveness
// and protection checks run before a refresh leaves the encoder.
- (void)refreshWindowAt:(uint64_t)now {
    @synchronized (self) {
        if (!_stopped && _windowImage && !_pending && now > _stamp && now - _stamp >= 4000000)
            [self enqueueImage:_windowImage];
    }
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sample ofType:(SCStreamOutputType)type {
    (void)stream;
    if (type != SCStreamOutputTypeScreen || !CMSampleBufferIsValid(sample)) return;
    NSArray *attachments = (__bridge NSArray *)CMSampleBufferGetSampleAttachmentsArray(sample, false);
    NSNumber *status = attachments.firstObject[SCStreamFrameInfoStatus];
    if (status.integerValue == SCFrameStatusStopped ||
        (_windowConfiguration && (status.integerValue == SCFrameStatusBlank ||
                                  status.integerValue == SCFrameStatusSuspended))) {
        [self fail:@"Screen capture stopped"];
        return;
    }
    if (!status || status.integerValue != SCFrameStatusComplete) return;
    CVPixelBufferRef image = CMSampleBufferGetImageBuffer(sample);
    if (image) [self submitImage:image window:_windowConfiguration != nil];
    else [self fail:@"Missing screen image"];
}
@end
