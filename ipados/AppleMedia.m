#import "AppleMedia.h"
#import "AppleMediaCore.h"
#import <AVFoundation/AVFoundation.h>
#import <AudioToolbox/AudioToolbox.h>
#import <VideoToolbox/VideoToolbox.h>
#import <mach/mach_time.h>

_Static_assert(SFAppleMediaMic == 1 && SFAppleMediaSpeaker == 2 && SFAppleMediaCamera == 4, "role bits");

static NSError *failure(NSString *message, NSInteger code) {
    return [NSError errorWithDomain:@"Screenferry.AppleMedia" code:code
                          userInfo:@{NSLocalizedDescriptionKey: message}];
}

typedef struct {
    AudioUnit unit;
    mach_timebase_info_data_t timebase;
    SFQueue mic, speaker;
    int16_t scratch[SFMaxSlice];
    _Atomic OSStatus fault;
    _Atomic bool live;
    _Atomic uint64_t micEpoch;
} SFAudio;

static uint64_t nanos(SFAudio *a, uint64_t ticks) {
    return (uint64_t)((__uint128_t)ticks * a->timebase.numer / a->timebase.denom);
}

static OSStatus recordPCM(void *ref, AudioUnitRenderActionFlags *flags, const AudioTimeStamp *time,
                          UInt32 bus, UInt32 count, AudioBufferList *unused) {
    SFAudio *a = ref;
    if (!atomic_load(&a->live)) return noErr;
    if (count > SFMaxSlice) {
        atomic_store(&a->fault, kAudioUnitErr_TooManyFramesToProcess);
        return noErr;
    }
    uint64_t epoch = atomic_load(&a->micEpoch);
    if (!(epoch & 1)) {
        AudioBufferList list = {1, {{1, count * 2, a->scratch}}};
        OSStatus status = AudioUnitRender(a->unit, flags, time, bus, count, &list);
        if (status || list.mBuffers[0].mDataByteSize != count * 2) {
            atomic_store(&a->fault, status ?: kAudio_ParamError);
            return noErr;
        }
    }
    uint64_t ticks = (time->mFlags & kAudioTimeStampHostTimeValid) ? time->mHostTime : mach_absolute_time();
    sf_capture(&a->mic, a->scratch, count, nanos(a, ticks), epoch);
    return noErr;
}

static OSStatus renderPCM(void *ref, AudioUnitRenderActionFlags *flags, const AudioTimeStamp *time,
                          UInt32 bus, UInt32 count, AudioBufferList *list) {
    SFAudio *a = ref;
    if (list->mNumberBuffers != 1 || !list->mBuffers[0].mData || list->mBuffers[0].mDataByteSize < count * 2) {
        atomic_store(&a->fault, kAudio_ParamError);
        return kAudio_ParamError;
    }
    AudioBuffer *b = &list->mBuffers[0];
    b->mDataByteSize = count * 2;
    if (atomic_load(&a->live)) sf_play(&a->speaker, b->mData, count, nanos(a, mach_absolute_time()));
    else memset(b->mData, 0, b->mDataByteSize);
    return noErr;
}

static OSStatus openAudio(SFAudio *a, BOOL mic, BOOL speaker) {
    AudioComponentDescription desc = {kAudioUnitType_Output,
        mic && speaker ? kAudioUnitSubType_VoiceProcessingIO : kAudioUnitSubType_RemoteIO,
        kAudioUnitManufacturer_Apple, 0, 0};
    AudioComponent component = AudioComponentFindNext(NULL, &desc);
    if (!component) return kAudio_ParamError;
    OSStatus status = AudioComponentInstanceNew(component, &a->unit);
    if (status) return status;
    UInt32 input = mic, output = speaker, bypass = 0, maxFrames = SFMaxSlice;
    AudioStreamBasicDescription format = {48000, kAudioFormatLinearPCM,
        kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked, 2, 1, 2, 1, 16, 0};
    AURenderCallbackStruct record = {recordPCM, a}, render = {renderPCM, a};
#define SET(prop, scope, bus, value) do { \
    status = AudioUnitSetProperty(a->unit, prop, kAudioUnitScope_##scope, bus, &(value), sizeof(value)); \
    if (status) return status; \
} while (0)
    SET(kAudioOutputUnitProperty_EnableIO, Input, 1, input);
    SET(kAudioOutputUnitProperty_EnableIO, Output, 0, output);
    SET(kAudioUnitProperty_MaximumFramesPerSlice, Global, 0, maxFrames);
    if (mic && speaker) SET(kAUVoiceIOProperty_BypassVoiceProcessing, Global, 0, bypass);
    if (mic) {
        SET(kAudioUnitProperty_StreamFormat, Output, 1, format);
        SET(kAudioOutputUnitProperty_SetInputCallback, Global, 0, record);
    }
    if (speaker) {
        SET(kAudioUnitProperty_StreamFormat, Input, 0, format);
        SET(kAudioUnitProperty_SetRenderCallback, Input, 0, render);
    }
#undef SET
    status = AudioUnitInitialize(a->unit);
    return status ?: AudioOutputUnitStart(a->unit);
}

typedef struct {
    AudioBuffer buffer;
    AudioStreamPacketDescription desc;
    UInt32 packets;
} SFConverterInput;

static OSStatus supplyPacket(AudioConverterRef converter, UInt32 *count, AudioBufferList *data,
                             AudioStreamPacketDescription **desc, void *context) {
    SFConverterInput *input = context;
    *count = input->packets;
    if (!*count) return 'wait'; // temporary starvation, not end of stream
    input->packets = 0;
    data->mNumberBuffers = 1;
    data->mBuffers[0] = input->buffer;
    if (desc) *desc = &input->desc;
    return noErr;
}

@implementation SFAppleOpus {
    AudioConverterRef _converter;
    BOOL _encode;
}
- (instancetype)initForEncoding:(BOOL)encode {
    if (!(self = [super init])) return nil;
    _encode = encode;
    AudioStreamBasicDescription pcm = {48000, kAudioFormatLinearPCM,
        kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked, 2, 1, 2, 1, 16, 0};
    AudioStreamBasicDescription opus = {48000, kAudioFormatOpus, 0, 0, SFFrames, 0, 1, 0, 0};
    if (AudioConverterNew(encode ? &pcm : &opus, encode ? &opus : &pcm, &_converter)) return nil;
    if (encode) {
        UInt32 bitrate = 32000;
        if (AudioConverterSetProperty(_converter, kAudioConverterEncodeBitRate, sizeof bitrate, &bitrate) ||
            ![self convert:[NSMutableData dataWithLength:SFFrames * 2]] || ![self reset]) return nil;
    } else {
        // Apple's decoder may trim its first output by 120 samples. Prime
        // with raw Opus silence, then require a full packet before offering.
        NSData *silence = [NSData dataWithBytes:"\xf8\xff\xfe" length:3];
        [self convert:silence];
        if (![self convert:silence]) return nil;
    }
    return self;
}
- (NSData *)convert:(NSData *)packet {
    if (_encode ? packet.length != SFFrames * 2 : !sf_opus_quantum(packet.bytes, packet.length)) return nil;
    UInt32 length = (UInt32)packet.length;
    SFConverterInput input = {{1, length, (void *)packet.bytes}, {0, SFFrames, length}, _encode ? SFFrames : 1};
    UInt32 size = _encode ? SFMaxOpus : SFFrames * 2;
    NSMutableData *result = [NSMutableData dataWithLength:size];
    AudioBufferList out = {1, {{1, size, result.mutableBytes}}};
    AudioStreamPacketDescription desc = {0};
    UInt32 expected = _encode ? 1 : SFFrames, count = expected;
    OSStatus status = AudioConverterFillComplexBuffer(_converter, supplyPacket, &input, &count,
                                                      &out, _encode ? &desc : NULL);
    if (status || count != expected || input.packets) return nil;
    size = out.mBuffers[0].mDataByteSize;
    if (_encode) {
        if (desc.mStartOffset || desc.mDataByteSize != size || !sf_opus_quantum(result.bytes, size)) return nil;
        result.length = size;
    } else if (size != SFFrames * 2) return nil;
    return result;
}
- (BOOL)reset { return AudioConverterReset(_converter) == noErr; }
- (void)dealloc { if (_converter) AudioConverterDispose(_converter); }
@end

static NSData *annexB(CMSampleBufferRef sample, bool hevc, bool *idr) {
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
    CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sample);
    if (!format || !block || CMSampleBufferGetNumSamples(sample) != 1) return nil;
    size_t size = CMBlockBufferGetDataLength(block), sets = 0;
    int width = 0;
    __typeof__(&CMVideoFormatDescriptionGetH264ParameterSetAtIndex) parameter = hevc
        ? CMVideoFormatDescriptionGetHEVCParameterSetAtIndex : CMVideoFormatDescriptionGetH264ParameterSetAtIndex;
    if (!size || size > SFMaxVideo || parameter(format, 0, NULL, NULL, &sets, &width) || !width) return nil;
    char *src = NULL;
    __attribute__((objc_precise_lifetime)) NSMutableData *copy = nil;
    if (!CMBlockBufferIsRangeContiguous(block, 0, size)) {
        copy = [NSMutableData dataWithLength:size];
        src = copy.mutableBytes;
        if (CMBlockBufferCopyDataBytes(block, 0, size, src)) return nil;
    } else if (CMBlockBufferGetDataPointer(block, 0, NULL, NULL, &src)) return nil;
    size_t capacity = MIN((size_t)SFMaxVideo, width == 4 ? size : size * 4);
    NSMutableData *body = [NSMutableData dataWithLength:capacity];
    size_t used;
    if (!sf_video_annex(hevc, (const uint8_t *)src, size, width, body.mutableBytes, capacity, &used, idr)) return nil;
    body.length = used;
    if (!*idr) return body;
    // Include VPS (HEVC), SPS and PPS on every restart.
    NSMutableData *out = [NSMutableData dataWithLength:4096];
    size_t prefix = 0;
    unsigned seen = 0;
    for (size_t i = 0; i < sets; ++i) {
        const uint8_t *bytes;
        size_t n;
        if (parameter(format, i, &bytes, &n, NULL, NULL) ||
            !sf_video_parameter(hevc, out.mutableBytes, out.length, &prefix, bytes, n, &seen)) return nil;
    }
    if (seen != (hevc ? 7u : 3u) || prefix + used > SFMaxVideo) return nil;
    out.length = prefix;
    [out appendData:body];
    return out;
}

static BOOL builtInRoute(AVAudioSession *session, SFAppleMediaRoles roles) {
    AVAudioSessionRouteDescription *route = session.currentRoute;
    return (!(roles & SFAppleMediaMic) ||
            (route.inputs.count == 1 && [route.inputs.firstObject.portType isEqual:AVAudioSessionPortBuiltInMic])) &&
           (!(roles & SFAppleMediaSpeaker) ||
            (route.outputs.count == 1 && [route.outputs.firstObject.portType isEqual:AVAudioSessionPortBuiltInSpeaker]));
}

// A new object per grant isolates late notifications and codec completions.
@interface SFMediaRun : NSObject <AVCaptureVideoDataOutputSampleBufferDelegate> {
@public
    SFAudio audio;
    NSString *workspace, *device;
    SFAppleMediaRoles roles;
    uint64_t generation;
    SFAppleMediaSend send;
    SFAppleMediaStopped stopped;
    dispatch_queue_t queue;
    BOOL closed;
    SFCameraFormat format;
    _Atomic uint64_t cameraEpoch; // odd when demanded, fences old encoder callbacks
    _Atomic bool needIDR;
    uint64_t acceptedVideo;  // main queue, only after AUX accepts a picture
@private
    dispatch_source_t timer;
    AVAudioSession *session;
    AVCaptureSession *camera;
    AVCaptureVideoDataOutput *video;
    VTCompressionSessionRef encoder;
    NSUInteger pending;
    uint64_t submittedVideo, runningEpoch, startNS; // capture queue
    dispatch_semaphore_t micCredit, videoCredit;
    NSData *silence;
    NSMutableArray *observers;
}
- (NSError *)begin;
- (NSError *)updateCamera;
- (void)close;
@end

@implementation SFMediaRun
- (void)close {
    if (closed) return;
    closed = YES;
    atomic_store(&audio.live, false);
    for (id observer in observers) [NSNotificationCenter.defaultCenter removeObserver:observer];
    [observers removeAllObjects];
    if (timer) dispatch_source_cancel(timer);
    if (audio.unit) {
        AudioOutputUnitStop(audio.unit);
        AudioUnitUninitialize(audio.unit);
        AudioComponentInstanceDispose(audio.unit);
        audio.unit = NULL;
    }
    [session setActive:NO withOptions:AVAudioSessionSetActiveOptionNotifyOthersOnDeactivation error:NULL];
    [self stopCamera];
}

- (void)stopCamera {
    runningEpoch = 0;
    [video setSampleBufferDelegate:nil queue:NULL];
    [camera stopRunning];
    pending = 0;
    if (encoder) {
        VTCompressionSessionInvalidate(encoder);
        CFRelease(encoder);
        encoder = NULL;
    }
}

- (void)fail:(NSError *)error {
    if (closed) return;
    SFAppleMediaStopped callback = stopped;
    [self close];
    dispatch_async(dispatch_get_main_queue(), ^{ callback(error); });
}

- (void)observe:(NSNotificationName)name object:(id)object {
    __weak SFMediaRun *weak = self;
    dispatch_queue_t target = queue;
    id token = [NSNotificationCenter.defaultCenter addObserverForName:name object:object queue:nil
        usingBlock:^(NSNotification *note) {
            if ([name isEqual:AVAudioSessionInterruptionNotification] &&
                [note.userInfo[AVAudioSessionInterruptionTypeKey] unsignedIntegerValue] == AVAudioSessionInterruptionTypeEnded) return;
            SFMediaRun *run = weak;
            if (!run) return;
            // iOS can post our own category change after setActive returns.
            if ([name isEqual:AVAudioSessionRouteChangeNotification] &&
                [note.userInfo[AVAudioSessionRouteChangeReasonKey] unsignedIntegerValue] == AVAudioSessionRouteChangeReasonCategoryChange &&
                builtInRoute(run->session, run->roles)) return;
            // Silence immediately even if teardown is queued behind an encode.
            atomic_store(&run->audio.live, false);
            dispatch_async(target, ^{ [run fail:failure(name, 2)]; });
        }];
    [observers addObject:token];
}

- (void)drain {
    if (!atomic_load(&audio.live)) return;
    OSStatus fault = atomic_load(&audio.fault);
    if (fault) {
        atomic_store(&audio.live, false);
        dispatch_async(queue, ^{ [self fail:failure(@"Audio I/O failed", fault)]; });
        return;
    }
    for (unsigned i = 0; i < SFDepth; ++i) {
        const SFPacket *p = sf_read_slot(&audio.mic);
        if (!p) break;
        uint64_t ns = p->ns, epoch = p->micEpoch;
        if (nanos(&audio, mach_absolute_time()) > ns + SFDepth * SFPacketNS ||
            dispatch_semaphore_wait(micCredit, DISPATCH_TIME_NOW)) {
            sf_consume(&audio.mic);
            continue;
        }
        NSData *data = sf_audible(epoch, atomic_load(&audio.micEpoch))
            ? [NSData dataWithBytes:p->pcm length:sizeof(p->pcm)] : silence;
        sf_consume(&audio.mic);
        dispatch_async(dispatch_get_main_queue(), ^{
            if (atomic_load(&self->audio.live) &&
                nanos(&self->audio, mach_absolute_time()) <= ns + SFDepth * SFPacketNS)
                self->send(self->workspace, self->device, self->generation, @"mic", ns,
                    sf_audible(epoch, atomic_load(&self->audio.micEpoch)) ? data : self->silence);
            dispatch_semaphore_signal(self->micCredit);
        });
    }
}

- (NSError *)updateCamera {
    uint64_t epoch = atomic_load(&cameraEpoch);
    if (runningEpoch && runningEpoch != epoch) [self stopCamera];
    if (!(epoch & 1) || runningEpoch || !atomic_load(&audio.live)) return nil;
    runningEpoch = epoch;
    startNS = nanos(&audio, mach_absolute_time());
    atomic_store(&needIDR, true);
    [video setSampleBufferDelegate:self queue:queue];
    [camera startRunning];
    return camera.running ? nil : failure(@"Camera did not start", 6);
}

- (NSError *)configureCamera:(AVCaptureDevice *)lens {
    AVCaptureDeviceFormat *best = nil;
    int bestWidth = INT_MAX;
    CMTime limit = CMTimeMake(1, format.fps), duration = kCMTimeInvalid;
    for (AVCaptureDeviceFormat *mode in lens.formats) {
        CMVideoDimensions d = CMVideoFormatDescriptionGetDimensions(mode.formatDescription);
        if (d.width > bestWidth || !sf_camera_mode(format, d.width, d.height)) continue;
        for (AVFrameRateRange *range in mode.videoSupportedFrameRateRanges) {
            CMTime interval = CMTimeMaximum(limit, range.minFrameDuration);
            if (CMTimeCompare(interval, range.maxFrameDuration) > 0) continue;
            if (d.width == bestWidth && CMTimeCompare(interval, duration) >= 0) continue;
            best = mode;
            bestWidth = d.width;
            duration = interval;
        }
    }
    if (!best) return failure(@"No compatible native front camera format", 5);
    NSError *error = nil;
    [camera beginConfiguration];
    if (![lens lockForConfiguration:&error]) {
        [camera commitConfiguration];
        return error ?: failure(@"Camera busy", 5);
    }
    lens.activeFormat = best;
    lens.activeVideoMinFrameDuration = duration;
    lens.activeVideoMaxFrameDuration = duration;
    [lens unlockForConfiguration];
    [camera commitConfiguration];

    // iOS 16+ can downscale in the capture pipeline. Keep the sensor's
    // orientation and never ask AVFoundation to stretch a preview buffer.
    AVCaptureConnection *connection = [video connectionWithMediaType:AVMediaTypeVideo];
    if ([connection isVideoRotationAngleSupported:0]) connection.videoRotationAngle = 0;
    if (!connection || connection.videoRotationAngle != 0 || lens.activeFormat != best)
        return failure(@"Camera mode unavailable", 5);
    video.automaticallyConfiguresOutputBufferDimensions = NO;
    video.deliversPreviewSizedOutputBuffers = NO;
    NSArray<NSNumber *> *types = video.availableVideoCVPixelFormatTypes;
    NSNumber *pixel = @(kCVPixelFormatType_420YpCbCr8BiPlanarFullRange);
    if (![types containsObject:pixel]) pixel = @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange);
    if (![types containsObject:pixel]) return failure(@"NV12 capture unavailable", 5);
    video.videoSettings = @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: pixel,
        (__bridge NSString *)kCVPixelBufferWidthKey: @(format.width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(format.height)
    };
    return nil;
}

- (NSError *)begin {
    observers = [NSMutableArray array];
    if (roles & SFAppleMediaCamera) {
        AVCaptureDevice *lens = [AVCaptureDevice defaultDeviceWithDeviceType:AVCaptureDeviceTypeBuiltInWideAngleCamera
            mediaType:AVMediaTypeVideo position:AVCaptureDevicePositionFront];
        if (!lens) return failure(@"No front camera", 3);
        NSError *error = nil;
        AVCaptureDeviceInput *input = [AVCaptureDeviceInput deviceInputWithDevice:lens error:&error];
        camera = [AVCaptureSession new];
        camera.automaticallyConfiguresApplicationAudioSession = NO;
        video = [AVCaptureVideoDataOutput new];
        video.alwaysDiscardsLateVideoFrames = YES;
        if (!input || ![camera canAddInput:input]) return error ?: failure(@"Camera input unavailable", 4);
        [camera addInput:input];
        if (![camera canAddOutput:video]) return failure(@"Camera output unavailable", 5);
        [camera addOutput:video];
        error = [self configureCamera:lens];
        if (error) return error;
        [self observe:AVCaptureSessionRuntimeErrorNotification object:camera];
        [self observe:AVCaptureSessionWasInterruptedNotification object:camera];
        videoCredit = dispatch_semaphore_create(1);
        error = [self updateCamera];
        if (error) return error;
    }
    BOOL mic = (roles & SFAppleMediaMic) != 0, speaker = (roles & SFAppleMediaSpeaker) != 0;
    if ((mic || speaker) && atomic_load(&audio.live)) {
        if (mic) {
            micCredit = dispatch_semaphore_create(SFDepth);
            silence = [NSMutableData dataWithLength:sizeof(audio.mic.slots[0].pcm)];
        }
        session = AVAudioSession.sharedInstance;
        BOOL duplex = mic && speaker;
        NSString *category = duplex ? AVAudioSessionCategoryPlayAndRecord :
            mic ? AVAudioSessionCategoryRecord : AVAudioSessionCategoryPlayback;
        NSError *error = nil;
        if (![session setCategory:category mode:duplex ? AVAudioSessionModeVoiceChat : AVAudioSessionModeDefault
                    options:duplex ? AVAudioSessionCategoryOptionDefaultToSpeaker : 0 error:&error] ||
            ![session setPreferredSampleRate:48000 error:&error] || ![session setActive:YES error:&error])
            return error ?: failure(@"Audio session unavailable", 7);
        [self observe:AVAudioSessionInterruptionNotification object:session];
        [self observe:AVAudioSessionMediaServicesWereLostNotification object:nil];
        [self observe:AVAudioSessionMediaServicesWereResetNotification object:nil];
        [self observe:AVAudioSessionRouteChangeNotification object:session];
        if (!builtInRoute(session, roles)) return failure(@"Built-in audio route required", 8);
        if (!atomic_load(&audio.live)) return nil;
        OSStatus status = openAudio(&audio, mic, speaker);
        if (status) return failure(@"Audio unit could not start", status);
        if (!builtInRoute(session, roles)) return failure(@"Built-in audio route required", 8);
        // Starting or stopping capture on demand can block the hardware queue
        // for much longer than the mic's four-packet freshness window.
        dispatch_queue_t drainQueue = dispatch_queue_create("screenferry.audio-drain", DISPATCH_QUEUE_SERIAL);
        timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, drainQueue);
        dispatch_source_set_timer(timer, DISPATCH_TIME_NOW, 5 * NSEC_PER_MSEC, NSEC_PER_MSEC);
        __weak SFMediaRun *weak = self;
        dispatch_source_set_event_handler(timer, ^{ [weak drain]; });
        dispatch_resume(timer);
    }
    return nil;
}

- (OSStatus)prepareEncoder {
    OSStatus status = VTCompressionSessionCreate(NULL, format.width, format.height,
        format.hevc ? kCMVideoCodecType_HEVC : kCMVideoCodecType_H264, NULL, NULL, NULL, NULL, NULL, &encoder);
    if (status) return status;
    NSDictionary *properties = @{
        (__bridge NSString *)kVTCompressionPropertyKey_RealTime: @YES,
        (__bridge NSString *)kVTCompressionPropertyKey_AllowFrameReordering: @NO,
        (__bridge NSString *)kVTCompressionPropertyKey_ProfileLevel: (__bridge NSString *)(format.hevc ?
            kVTProfileLevel_HEVC_Main_AutoLevel : kVTProfileLevel_H264_Baseline_AutoLevel),
        (__bridge NSString *)kVTCompressionPropertyKey_MaxKeyFrameInterval: @0,
        (__bridge NSString *)kVTCompressionPropertyKey_ExpectedFrameRate: @(format.fps),
        (__bridge NSString *)kVTCompressionPropertyKey_AverageBitRate: @2500000
    };
    status = VTSessionSetProperties(encoder, (__bridge CFDictionaryRef)properties);
    return status ?: VTCompressionSessionPrepareToEncodeFrames(encoder);
}

- (void)captureOutput:(AVCaptureOutput *)output didDropSampleBuffer:(CMSampleBufferRef)sample
       fromConnection:(AVCaptureConnection *)connection {
    atomic_store(&needIDR, true);
}

- (void)captureOutput:(AVCaptureOutput *)output didOutputSampleBuffer:(CMSampleBufferRef)sample
       fromConnection:(AVCaptureConnection *)connection {
    uint64_t epoch = runningEpoch;
    if (!atomic_load(&audio.live) || !epoch || epoch != atomic_load(&cameraEpoch)) return;
    if (pending >= 2) { atomic_store(&needIDR, true); return; }
    CVImageBufferRef image = CMSampleBufferGetImageBuffer(sample);
    CMTime pts = CMSampleBufferGetPresentationTimeStamp(sample);
    CMClockRef clock = camera.synchronizationClock;
    if (!image || !clock || !CMTIME_IS_NUMERIC(pts)) { atomic_store(&needIDR, true); return; }
    if (CVPixelBufferGetWidth(image) != format.width || CVPixelBufferGetHeight(image) != format.height) {
        [self fail:failure(@"Unexpected camera dimensions", 5)]; return;
    }
    CMTime captured = CMSyncConvertTime(pts, clock, CMClockGetHostTimeClock());
    captured = CMTimeConvertScale(captured, 1000000000, kCMTimeRoundingMethod_Default);
    if (!CMTIME_IS_NUMERIC(captured) || captured.value < 0) { atomic_store(&needIDR, true); return; }
    uint64_t ns = (uint64_t)captured.value;
    if (ns < startNS || !sf_picture_fresh(ns, nanos(&audio, mach_absolute_time()))) {
        atomic_store(&needIDR, true); return;
    }
    if (!encoder) {
        OSStatus status = [self prepareEncoder];
        if (status) { [self fail:failure(@"Camera encoder unavailable", status)]; return; }
    }
    bool hevc = format.hevc;
    uint64_t sequence = ++submittedVideo;
    dispatch_queue_t target = queue;
    __weak SFMediaRun *weak = self;
    ++pending;
    NSDictionary *options = atomic_exchange(&needIDR, false)
        ? @{(__bridge NSString *)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES} : nil;
    OSStatus result = VTCompressionSessionEncodeFrameWithOutputHandler(encoder, image, pts,
        CMSampleBufferGetDuration(sample), (__bridge CFDictionaryRef)options, NULL,
        ^(OSStatus status, VTEncodeInfoFlags flags, CMSampleBufferRef encoded) {
            BOOL dropped = (flags & kVTEncodeInfo_FrameDropped) != 0;
            bool idr = false;
            NSData *data = !status && !dropped && encoded ? annexB(encoded, hevc, &idr) : nil;
            dispatch_async(target, ^{
                SFMediaRun *run = weak;
                if (!run || run->closed || epoch != atomic_load(&run->cameraEpoch)) return;
                --run->pending;
                if (status || (!dropped && !data)) [run fail:failure(@"Invalid camera output", status ?: 9)];
                else if (!data || dispatch_semaphore_wait(run->videoCredit, DISPATCH_TIME_NOW)) {
                    atomic_store(&run->needIDR, true);
                } else {
                    dispatch_async(dispatch_get_main_queue(), ^{
                        if (atomic_load(&run->audio.live) && epoch == atomic_load(&run->cameraEpoch)) {
                            if (sf_picture_follows(run->acceptedVideo, sequence, idr) &&
                                sf_picture_fresh(ns, nanos(&run->audio, mach_absolute_time())) &&
                                run->send(run->workspace, run->device, run->generation, @"camera", ns, data))
                                run->acceptedVideo = sequence;
                            else
                                atomic_store(&run->needIDR, true);
                        }
                        dispatch_semaphore_signal(run->videoCredit);
                    });
                }
            });
        });
    if (result) [self fail:failure(@"Could not encode camera frame", result)];
}
@end

@implementation SFAppleMedia {
    SFMediaRun *_run;
    uint64_t _previous;
}
- (BOOL)startWithWorkspaceID:(NSString *)workspaceID deviceID:(NSString *)deviceID
                  generation:(uint64_t)generation roles:(SFAppleMediaRoles)roles
                cameraFormat:(SFCameraFormat)format demanded:(BOOL)demanded
                        send:(SFAppleMediaSend)send ready:(dispatch_block_t)ready
                     stopped:(SFAppleMediaStopped)stopped {
    if (_run || !workspaceID.length || !deviceID.length || !send || !ready || !stopped ||
        ((roles & SFAppleMediaCamera) && !sf_camera_valid(format)) ||
        !sf_grant(roles, generation, _previous,
            !(roles & SFAppleMediaMic) || AVAudioApplication.sharedInstance.recordPermission == AVAudioApplicationRecordPermissionGranted,
            !(roles & SFAppleMediaCamera) || [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeVideo] == AVAuthorizationStatusAuthorized))
        return NO;

    // AVAudioSession is process-wide. Finish an old run's teardown before
    // touching that session again, even after navigating to another profile.
    static dispatch_queue_t hardware;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ hardware = dispatch_queue_create("screenferry.apple-media", DISPATCH_QUEUE_SERIAL); });
    SFMediaRun *run = [SFMediaRun new];
    run->queue = hardware;
    run->workspace = [workspaceID copy];
    run->device = [deviceID copy];
    run->generation = generation;
    run->roles = roles;
    run->format = format;
    atomic_store(&run->cameraEpoch, demanded ? 1 : 0);
    run->send = [send copy];
    run->stopped = [stopped copy];
    mach_timebase_info(&run->audio.timebase);
    atomic_store(&run->audio.live, true);
    _run = run;
    _previous = generation;
    dispatch_async(hardware, ^{
        if (!atomic_load(&run->audio.live)) return;
        NSError *problem = [run begin];
        if (problem) [run fail:problem];
        else dispatch_async(dispatch_get_main_queue(), ^{
            if (atomic_load(&run->audio.live)) ready();
        });
    });
    return YES;
}
- (void)setCameraDemanded:(BOOL)demanded {
    SFMediaRun *run = _run;
    if (!run || !(run->roles & SFAppleMediaCamera) || !atomic_load(&run->audio.live)) return;
    if (demanded) atomic_store(&run->needIDR, true);
    if ((atomic_load(&run->cameraEpoch) & 1) == (unsigned)demanded) return;
    atomic_fetch_add(&run->cameraEpoch, 1);
    run->acceptedVideo = 0;
    dispatch_async(run->queue, ^{
        if (!atomic_load(&run->audio.live)) return;
        NSError *error = [run updateCamera];
        if (error) [run fail:error];
    });
}
- (BOOL)setMicMuted:(BOOL)muted {
    SFMediaRun *run = _run;
    if (!run || !(run->roles & SFAppleMediaMic) || !atomic_load(&run->audio.live)) return NO;
    if ((atomic_load(&run->audio.micEpoch) & 1) != (unsigned)muted)
        atomic_fetch_add(&run->audio.micEpoch, 1);
    return YES;
}
- (BOOL)playPCM16:(NSData *)pcm timestampNS:(uint64_t)timestampNS workspaceID:(NSString *)workspaceID
         deviceID:(NSString *)deviceID generation:(uint64_t)generation {
    SFMediaRun *r = _run;
    if (!r || !atomic_load(&r->audio.live)) return NO;
    return sf_enqueue(&r->audio.speaker, r->roles & SFAppleMediaSpeaker,
        [r->workspace isEqualToString:workspaceID], [r->device isEqualToString:deviceID],
        r->generation, generation, timestampNS, pcm.bytes, pcm.length, nanos(&r->audio, mach_absolute_time()));
}
- (void)stop {
    SFMediaRun *run = _run;
    if (!run) return;
    atomic_store(&run->audio.live, false);
    _run = nil;
    dispatch_async(run->queue, ^{ [run close]; });
}
- (void)dealloc {
    [self stop];
}
@end
