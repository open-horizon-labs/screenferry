package dev.daylight.display;

import android.hardware.camera2.*;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.SessionConfiguration;
import android.media.*;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Range;
import android.util.Size;
import android.view.Surface;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.Collections;

final class MediaCamera extends CameraDevice.StateCallback {
    private final MediaSession owner;
    private final MediaWire.Burst burst;
    private final MediaWire.CameraFormat format;
    private final Size size;
    private final Range<Integer> fps;
    private final Handler main = new Handler(Looper.getMainLooper());
    private Surface surface;
    private CameraDevice camera;
    private volatile boolean closed;

    MediaCamera(MediaSession owner, MediaWire.Burst burst, Size size, Range<Integer> fps) {
        this.owner = owner;
        this.burst = burst;
        this.format = owner.wire.format;
        this.size = size;
        this.fps = fps;
    }
    private boolean active() { return !closed && owner.active() && burst.active(); }
    private void failed() { if (active()) owner.stop("Camera unavailable. Sharing stopped."); }
    @Override public void onDisconnected(CameraDevice device) { device.close(); failed(); }
    @Override public void onError(CameraDevice device, int code) { device.close(); failed(); }
    @Override public synchronized void onOpened(CameraDevice device) {
        if (!active()) { device.close(); return; }
        camera = device;
        try {
            CaptureRequest.Builder capture = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
            capture.addTarget(surface);
            if (fps != null) capture.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, fps);
            // Android REALTIME is elapsedRealtimeNanos (including suspend), not wall time.
            OutputConfiguration output = new OutputConfiguration(surface);
            if (Build.VERSION.SDK_INT >= 33) output.setTimestampBase(OutputConfiguration.TIMESTAMP_BASE_REALTIME);
            CameraCaptureSession.StateCallback callback = new CameraCaptureSession.StateCallback() {
                @Override public void onConfigured(CameraCaptureSession session) {
                    if (!active()) { session.close(); return; }
                    try { session.setRepeatingRequest(capture.build(), null, main); }
                    catch (CameraAccessException | IllegalStateException | IllegalArgumentException e) { failed(); }
                }
                @Override public void onConfigureFailed(CameraCaptureSession session) { failed(); }
            };
            device.createCaptureSession(new SessionConfiguration(SessionConfiguration.SESSION_REGULAR,
                    Collections.singletonList(output), main::post, callback));
        } catch (CameraAccessException | IllegalStateException | IllegalArgumentException e) { failed(); }
    }
    synchronized void closeCamera() {
        closed = true;
        if (camera != null) camera.close();
    }

    static String hardwareHevc(Size size, int fps) {
        for (MediaCodecInfo codec : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (!codec.isEncoder() || !codec.isHardwareAccelerated()) continue;
            for (String type : codec.getSupportedTypes()) {
                if (!MediaFormat.MIMETYPE_VIDEO_HEVC.equalsIgnoreCase(type)) continue;
                MediaCodecInfo.CodecCapabilities caps = codec.getCapabilitiesForType(type);
                if (size != null && !caps.getVideoCapabilities().areSizeAndRateSupported(
                        size.getWidth(), size.getHeight(), fps)) continue;
                for (int color : caps.colorFormats)
                    if (color == MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface) return codec.getName();
            }
        }
        return null;
    }

    static Size selectSize(CameraCharacteristics info, MediaWire.CameraFormat format) throws IOException {
        Size best = null;
        Size[] sizes = info.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP).getOutputSizes(MediaCodec.class);
        if (sizes != null) for (Size size : sizes) {
            if (format.better(size.getWidth(), size.getHeight(), best == null ? 0 : best.getWidth())) best = size;
        }
        if (best == null) throw new IOException("No compatible capture size");
        return best;
    }

    static Range<Integer> selectFps(CameraCharacteristics info, int fps) {
        Range<Integer> best = null;
        for (Range<Integer> range : info.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)) {
            if (range.getUpper() <= fps && (best == null || range.getUpper() > best.getUpper() ||
                    (range.getUpper().equals(best.getUpper()) && range.getLower() > best.getLower()))) best = range;
        }
        // If every sensor mode is faster, the encoder surface still caps input.
        return best;
    }

    private MediaCodec createEncoder() throws IOException {
        String mime = format.hevc ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
        String name = format.hevc ? hardwareHevc(size, format.fps) : null;
        if (format.hevc && name == null) throw new IOException("No hardware HEVC encoder for this size");
        MediaFormat video = MediaFormat.createVideoFormat(mime, size.getWidth(), size.getHeight());
        video.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        video.setInteger(MediaFormat.KEY_PROFILE, format.hevc ? MediaCodecInfo.CodecProfileLevel.HEVCProfileMain
                : MediaCodecInfo.CodecProfileLevel.AVCProfileBaseline);
        video.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
        video.setInteger(MediaFormat.KEY_FRAME_RATE, format.fps);
        video.setFloat(MediaFormat.KEY_MAX_FPS_TO_ENCODER, format.fps);
        video.setInteger(MediaFormat.KEY_BIT_RATE, 1800000);
        for (int interval = -1; ; interval = 60) {
            video.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, interval);
            MediaCodec encoder = name == null ? MediaCodec.createEncoderByType(mime) : MediaCodec.createByCodecName(name);
            try {
                encoder.configure(video, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
                return encoder;
            } catch (IllegalArgumentException | IllegalStateException rejected) {
                encoder.release();
                if (interval != -1) throw rejected;
            }
        }
    }
    void stream(byte[] packet) throws IOException, CameraAccessException {
        if (!active()) return;
        MediaCodec encoder = createEncoder();
        try {
            if (!active()) return;
            surface = encoder.createInputSurface();
            encoder.start();
            requestKey(encoder);
            owner.check();
            // Older encoder surfaces use MONOTONIC. Pin the offset before capture:
            // sampling it after wake would re-date an image queued before sleep.
            long offsetUs = Build.VERSION.SDK_INT >= 33 ? 0 : MediaSession.now() - System.nanoTime() / 1000;
            if (!active()) return;
            owner.panel.cameras.openCamera(owner.camera, this, main);
            drain(encoder, offsetUs, packet);
        } finally {
            closeCamera();
            if (surface != null) surface.release();
            encoder.release();
        }
    }

    private static void requestKey(MediaCodec encoder) {
        Bundle sync = new Bundle();
        sync.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
        encoder.setParameters(sync);
    }
    private void drain(MediaCodec encoder, long offsetUs, byte[] packet) throws IOException {
        MediaCodec.BufferInfo frame = new MediaCodec.BufferInfo();
        byte[] headers = null;
        boolean first = true;
        while (active()) {
            int index = encoder.dequeueOutputBuffer(frame, 20000);
            if (owner.wire.cameraExpired(MediaSession.now())) throw new IOException("Camera stalled");
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                MediaFormat output = encoder.getOutputFormat();
                // HEVC includes VPS, SPS and PPS together in csd-0.
                ByteBuffer config = output.getByteBuffer("csd-0");
                ByteBuffer pps = format.hevc ? null : output.getByteBuffer("csd-1");
                if (config == null || (!format.hevc && pps == null)) throw new IOException("Missing camera headers");
                headers = new byte[config.remaining() + (pps == null ? 0 : pps.remaining())];
                ByteBuffer data = ByteBuffer.wrap(headers).put(config);
                if (pps != null) data.put(pps);
            }
            if (index < 0) continue;
            try {
                if ((frame.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0 || frame.size == 0) continue;
                if ((frame.flags & (MediaCodec.BUFFER_FLAG_PARTIAL_FRAME | MediaCodec.BUFFER_FLAG_END_OF_STREAM)) != 0)
                    throw new IOException("Incomplete camera frame");
                boolean key = (frame.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                if (key && headers == null) throw new IOException("Missing camera codec configuration");
                int prefix = key ? headers.length : 0;
                if (frame.size > MediaWire.MAX_VIDEO - prefix) throw new IOException("Oversized camera frame");
                if (key) System.arraycopy(headers, 0, packet, 12, prefix);
                encoder.getOutputBuffer(index).get(packet, 12 + prefix, frame.size);
                owner.check();
                if (!burst.camera(packet, prefix + frame.size, frame.presentationTimeUs + offsetUs, key)) {
                    if (active()) requestKey(encoder);
                    continue;
                }
                if (first) { first = false; owner.cameraReady(); }
            } finally { encoder.releaseOutputBuffer(index, false); }
        }
    }
}
