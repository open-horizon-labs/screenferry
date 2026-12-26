package dev.daylight.display;

import android.hardware.camera2.*;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.SessionConfiguration;
import android.media.*;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Size;
import android.view.Surface;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.Collections;

final class MediaCamera extends CameraDevice.StateCallback {
    private final MediaSession owner;
    private final Handler main = new Handler(Looper.getMainLooper());
    private Surface surface;
    private CameraDevice camera;
    private boolean closed;

    MediaCamera(MediaSession owner) { this.owner = owner; }
    private void failed() { owner.stop("Camera unavailable. Sharing stopped."); }
    @Override public void onDisconnected(CameraDevice device) { device.close(); failed(); }
    @Override public void onError(CameraDevice device, int code) { device.close(); failed(); }
    @Override public synchronized void onOpened(CameraDevice device) {
        if (closed || !owner.active()) { device.close(); return; }
        camera = device;
        try {
            CaptureRequest.Builder capture = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
            capture.addTarget(surface);
            // Android REALTIME is elapsedRealtimeNanos (including suspend), not wall time.
            OutputConfiguration output = new OutputConfiguration(surface);
            if (Build.VERSION.SDK_INT >= 33) output.setTimestampBase(OutputConfiguration.TIMESTAMP_BASE_REALTIME);
            CameraCaptureSession.StateCallback callback = new CameraCaptureSession.StateCallback() {
                @Override public void onConfigured(CameraCaptureSession session) {
                    if (!owner.active()) { session.close(); return; }
                    try { session.setRepeatingRequest(capture.build(), null, main); }
                    catch (CameraAccessException | IllegalStateException | IllegalArgumentException e) { failed(); }
                }
                @Override public void onConfigureFailed(CameraCaptureSession session) { failed(); }
            };
            device.createCaptureSession(new SessionConfiguration(SessionConfiguration.SESSION_REGULAR,
                    Collections.singletonList(output), main::post, callback));
        } catch (CameraAccessException | IllegalStateException | IllegalArgumentException e) { failed(); }
    }
    private synchronized void closeCamera() {
        closed = true;
        if (camera != null) camera.close();
    }
    void stream() throws IOException, CameraAccessException {
        CameraManager manager = owner.panel.cameras;
        CameraCharacteristics info = manager.getCameraCharacteristics(owner.camera);
        Size best = null;
        for (Size size : info.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP).getOutputSizes(MediaCodec.class)) {
            int w = size.getWidth(), h = size.getHeight(), pixels = w * h;
            if (w * 9 == h * 16 && pixels <= 1280 * 720
                    && (best == null || pixels > best.getWidth() * best.getHeight())) best = size;
        }
        if (best == null) throw new IOException("No compatible capture size");
        MediaFormat format = MediaFormat.createVideoFormat("video/avc", best.getWidth(), best.getHeight());
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        format.setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.AVCProfileBaseline);
        format.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
        format.setInteger(MediaFormat.KEY_FRAME_RATE, 15);
        format.setFloat(MediaFormat.KEY_MAX_FPS_TO_ENCODER, 15f);
        format.setInteger(MediaFormat.KEY_BIT_RATE, 1800000);
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        MediaCodec encoder = MediaCodec.createEncoderByType("video/avc");
        try {
            encoder.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            surface = encoder.createInputSurface();
            encoder.start();
            owner.check();
            // Older encoder surfaces use MONOTONIC. Pin the offset before capture:
            // sampling it after wake would re-date an image queued before sleep.
            long offsetUs = Build.VERSION.SDK_INT >= 33 ? 0 : MediaSession.now() - System.nanoTime() / 1000;
            manager.openCamera(owner.camera, this, main);
            drain(encoder, offsetUs);
        } finally {
            closeCamera();
            if (surface != null) surface.release();
            encoder.release();
        }
    }
    private void drain(MediaCodec encoder, long offsetUs) throws IOException {
        MediaCodec.BufferInfo frame = new MediaCodec.BufferInfo();
        byte[] packet = new byte[12 + MediaWire.MAX_VIDEO];
        byte[] headers = null;
        boolean first = true, requestedKey = false;
        owner.wire.startCamera();
        while (owner.active()) {
            int index = encoder.dequeueOutputBuffer(frame, 20000);
            if (owner.wire.cameraExpired(MediaSession.now())) throw new IOException("Camera stalled");
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                MediaFormat output = encoder.getOutputFormat();
                ByteBuffer sps = output.getByteBuffer("csd-0"), pps = output.getByteBuffer("csd-1");
                headers = new byte[sps.remaining() + pps.remaining()];
                ByteBuffer.wrap(headers).put(sps).put(pps);
            }
            if (index < 0) continue;
            try {
                if ((frame.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0 || frame.size == 0) continue;
                if ((frame.flags & (MediaCodec.BUFFER_FLAG_PARTIAL_FRAME | MediaCodec.BUFFER_FLAG_END_OF_STREAM)) != 0)
                    throw new IOException("Incomplete H.264 frame");
                boolean key = (frame.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                if (key && headers == null) throw new IOException("Missing camera codec configuration");
                int prefix = key ? headers.length : 0;
                if (frame.size > MediaWire.MAX_VIDEO - prefix) throw new IOException("Oversized camera frame");
                if (key) System.arraycopy(headers, 0, packet, 12, prefix);
                encoder.getOutputBuffer(index).get(packet, 12 + prefix, frame.size);
                owner.check();
                if (!owner.wire.camera(packet, prefix + frame.size, frame.presentationTimeUs + offsetUs, key)) {
                    if (!requestedKey) {
                        Bundle sync = new Bundle();
                        sync.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
                        encoder.setParameters(sync);
                        requestedKey = true;
                    }
                    continue;
                }
                requestedKey = false;
                if (first) { first = false; owner.ready(); }
            } finally { encoder.releaseOutputBuffer(index, false); }
        }
    }
}
