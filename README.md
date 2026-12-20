# Screenferry

Use an Android tablet, iPad or Apple Vision Pro as a second screen for Hyprland over USB or Wi-Fi. Extend the desktop onto a separate workspace or mirror an existing display. The receivers decode H.264 in hardware and send input back to the same Linux cursor.

[Install the host](#install-and-run) · [iPad](#ipad-over-usb-or-wi-fi) · [Vision Pro](#apple-vision-pro-over-usb-or-wi-fi) · [Check setup](#checking-the-setup) · [Compare with Moonlight](#compared-with-sunshine-and-moonlight)

## Desktop control

Open **Screenferry** on Omarchy. Each tablet appears once. Select it, then choose **Extend desktop · separate workspace** and click **Extend desktop**, or choose **Mirror** an existing output and click **Mirror display**. If the tablet is available over both USB and Wi-Fi, use the connection selector to choose one. Disconnect its running session before switching transports. Other tablets keep streaming.

**Start from the tablet.** Open Screenferry and tap a computer marked **USB** or **Wi-Fi**. Approve the connect request in the window that opens on that computer, or in its Screenferry tray menu. Its launcher can be closed. USB needs a data cable and authorization of the computer in Android’s USB debugging prompt.

**First Wi-Fi connection.** Put both devices on the same local network and enable **Developer options → Wireless debugging** on Android. From the tablet, tap the computer marked **Pair over Wi-Fi**, or start on the computer with **Find Wi-Fi tablet…**. On Android choose **Pair device with pairing code**. In the desktop picker select the **Pair** entry and enter the six-digit code, then select the tablet’s **Connect** entry. Screenferry discovers both ports. Return to the app to pick the computer. Previously seen wireless services reconnect when they reappear.

The desktop app installs the built receiver APK on a selected authorized tablet if it is missing. Upgrade an older installation with `adb install -r`.

## Tray

The tray shows **Connecting…** until Android confirms its first rendered frame. A failed encoder leaves a diagnostic in the tablet submenu. Older receivers show **Display unconfirmed**.

Open the display icon in the Omarchy tray to see each tablet, its active transport and negotiated pixel dimensions. Its submenu connects or disconnects that tablet. **Resolution** applies Native, 75%, or 50% to the active tablet by reconnecting it automatically. For an offline tablet the choice takes effect at its next connection. Your saved desktop layout keeps its native dimensions. Mirrors use the source stream’s dimensions. On Android, use **Resolution → Hide overlays** or a two-finger tap on the display to hide and restore the controls. A two-finger drag scrolls. Press Android Back to open display controls and request a disconnect. The host tray can approve or decline a tablet’s request. The tablet can cancel a pending request. Unanswered requests expire after 55 seconds.

While connected, choose **Mirror / extend, frame rate and diagnostics…** in the launcher or the tablet’s tray submenu. Select the source and click **Apply to tablet** to reconnect. The stream can target 15, 30 or 60 fps. Extended outputs request the same refresh rate from Hyprland. Mirrors leave the source monitor’s refresh rate alone. All viewers of a shared capture use its rate. **Measure performance** samples three seconds of the active stream. For iPad it reports Metal frame presentations, video payload bandwidth, iPad app CPU, and Linux sender plus shared capture CPU. CPU percentages are relative to one core. Android also reports presentation intervals. Use wdisplays or Hyprmoncfg to position the extended output.

## Independent desktops and shared mirrors

On Apple silicon, Screenferry times a single hardware encoder at each picture size and caches the result until reboot. The first connection at a new size can take a few extra seconds. Starting a capture while another encoder is busy uses a separate measurement. For a 60 fps request, an iPad or Vision Pro extension can run at 60, 45 or 30 Hz. If the encoder cannot be timed, Screenferry uses a conservative estimate of 180 megapixels per second. The launcher shows the requested rate; the tray reports when the desktop refreshes more slowly.

Capture follows screen changes. The standard recorder sends about one frame per second when nothing changes. Direct capture can stop sending video entirely after a final sharpened frame. The connection stays open, so an idle picture does not mean the encoder has powered down. A viewer that joins or falls behind requests a fresh keyframe rather than waiting for the next scheduled one.

Screenferry can recover from a compositor resetting an extended output to a different resolution. If capture fails after a reset, the host restores the requested mode and restarts capture while keeping viewers connected. Mirrored displays are never reconfigured. For best results, configure your monitor manager to keep active headless modes on profile changes.

Each physical device gets a stable output name across transports. An existing primary DC-1 retains `DAYLIGHT-DC1` and its Hyprmoncfg layout. New Android outputs use `SCREENFERRY-<model>-<id>`. Existing Hyprmoncfg profiles naming a matching `DAYLIGHT-<model>-<id>` retain that name. For a single video stream, the host fits the receiver’s requested dimensions inside 4096×2304 while preserving the aspect ratio, then aligns the result for the encoder. Vision Pro’s 5K mode uses two streams. The receiver maps input to the displayed picture.

Screenferry encodes in hardware when it can and in software (libx264) otherwise: when the computer has no hardware H.264 encoder that ffmpeg's `h264_v4l2m2m` can open, or when every Apple encoder already carries a capture. Hardware decode is still required on the receiver. Some Apple silicon systems have one encoder that allows one encode at a time; there, choose **Software encoder** when starting a second independent output. For the same picture on additional tablets, select **Mirror DAYLIGHT-DC1** (or any already-streaming output). Compatible viewers share the existing encoder regardless of the new viewer's encoder setting. The capture stays alive until its last viewer leaves. A receiver that cannot decode the shared dimensions needs an independent session. Earlier receiver versions use a separate fixed-size compatibility stream.

## Install and run

The host needs Python 3, Hyprland, systemd user services, ADB, and the dependencies to build wf-recorder. The desktop control uses GTK 3, PyGObject and the AyatanaAppIndicator3 introspection bindings. LAN discovery needs avahi-daemon, avahi-browse and avahi-publish-service on Linux, plus multicast DNS between the devices. The installer enables the screenferry-discovery user service for the graphical session. Run `host/build` and `host/install-launcher`. The desktop control defaults to ADB port 5049. Set `ANDROID_ADB_SERVER_PORT` for a different desktop-control server. The command-line sender defaults to 5037.

Direct Apple hardware capture also needs recent Wayland protocols (including `ext-image-copy-capture-v1`), GBM, EGL, OpenGL ES, libdrm, libswscale and xxHash development files. `host/build` reports if this path is unavailable. Standard capture still works without it.

Build the receiver with `android/build`. Set `ANDROID_JAR` to Android platform 33 or newer and `BUILD_TOOLS` to an Android build-tools directory. On ARM Linux set `AAPT2` to a native aapt2. The script creates a debug-signed APK using javac, D8 and apksigner. Android 11 or newer is required.

```sh
adb -P 5049 devices -l
adb -P 5049 -s SERIAL install -r build/daylight-display.apk
./screenferry --adb-port 5049 --serial SERIAL
./screenferry --adb-port 5049 --serial OTHER_SERIAL --mirror DAYLIGHT-DC1
```

A private Unix socket per capture fans out framed H.264 access units. Each subscriber has its own bounded queue. Late and lagging clients resume at an IDR with SPS/PPS. The tablet connection travels inside ADB's USB or paired wireless transport. Android uses network access for DNS-SD and pairing invitations. A LAN invitation can notify the computer about pairing. Display requests use a separate shell/root-only Android socket over authorized ADB. Video and touch also stay inside ADB. Version 3 negotiates dimensions; V1/V2 receivers remain supported. Use `tools/sample --adb-port 5049 --serial SERIAL` to measure a session started from the control. Host CPU includes the entire shared capture cost.

### iPad over USB or Wi-Fi

Tap **Resolution** in the upper-right corner of the streaming iPad to choose Native, 75%, or 50%. Choose **Hide overlays** in that menu for an unobstructed desktop. A two-finger tap on the stream shows or hides the controls; a two-finger drag still scrolls. The iPad remembers this choice. On Linux the same setting is available in the launcher and the active display settings. Changing resolution reconnects the stream automatically.

The iPadOS 17+ receiver uses VideoToolbox for H.264 decoding and sends touch events back over the streaming connection. Build the unsigned IPA on macOS with the iPhoneOS SDK using `ipados/build`. A development install needs a profile for `com.muness.screenferry` that includes the iPad and the signing certificate. Use your own bundle identifier and development profile when signing for your devices.

On Linux, install libimobiledevice and libusbmuxd and pair the iPad over USB. After installing the signed app, open Screenferry on the iPad and select it in the Linux tray or launcher. The sender waits for the iPad to present its first frame before showing the session as connected. For Wi-Fi, keep Screenferry open during the first trusted USB connection and allow Local Network access on the iPad. The Linux discovery service provisions a per-iPad credential and its TLS certificate fingerprint over USB. After pairing, the cable is optional.

On the same LAN, open Screenferry on the iPad. Select the host under **Choose a computer** and approve the request in the Linux tray, or select **iPad → Connect over Wi-Fi** directly in the tray. Once paired, an active USB session can continue over Wi-Fi if you unplug the cable. Both routes share the iPad’s output and layout. Bonjour advertises the computer as `_sfr-ipad._tcp`; the host listens on TCP 47834. If the host firewall filters inbound connections, allow that port from the tablet’s LAN.

### Apple Vision Pro over USB or Wi-Fi

Screenferry displays the Linux desktop in a flat, resizable visionOS window. **Start with Wide** for two apps side by side. If 5K feels too wide, choose **Wide**, not **Ultrawide**: both Ultrawide modes have the same proportions.

#### Connect the headset

1. Update the Linux host first. On a Mac with the visionOS SDK, build the visionOS 2+ receiver with `PLATFORM=visionos ipados/build`. Sign the app with a development profile that covers its bundle identifier and the headset. Enable Developer Mode and close Screenferry on the headset before installing the update.
2. For the first connection, use a Developer Strap and a USB data cable. Linux needs libimobiledevice and a version of usbmuxd that recognizes Vision Pro (newer than 1.1.1). Keep the headset awake, pair it with the computer, then open Screenferry. In the Linux tray, select the headset and extend the desktop.
3. For Wi-Fi, allow Local Network access and keep Screenferry open during the trusted USB connection. After pairing, you can unplug the cable. On the same LAN, select the host under **Choose a computer** and approve the request in the Linux tray.

#### Choose a shape

While the desktop is visible, pinch the **sliders** at the top of the right sidebar. Under **Shape**, select a mode. Screenferry switches to 100% resolution and reconnects automatically. The window changes shape after a few seconds.

| Shape | Desktop pixels | Aspect ratio | Best for |
|---|---:|---:|---|
| Standard | 2240 × 1260 | 16:9 | One main window |
| Wide | 2944 × 1260 | ≈21:9 | Two windows side by side |
| Ultrawide | 4096 × 1152 | 32:9 | Two 2048 × 1152 work areas |
| 5K Ultrawide | 5120 × 1440 | 32:9 | Two 2560 × 1440 work areas |

**5K Ultrawide** needs direct capture and two free Apple hardware encoders, one per half. The headset presents the halves as one desktop. If the host cannot reserve both encoders or lacks direct capture, it requests 4096 × 1152 instead. Check **Connection stats** for the actual stream size and frame rate. The 60 Hz target is not a guarantee of 60 fps.

#### Control the desktop

Use the computer’s keyboard and pointer. To scroll, look at the desktop, pinch and drag. In the sliders menu, **Pinch and drag to scroll** is on by default. **Pinch to click** is off by default. Enable **Share pointer** to use a mouse or trackpad paired with Vision Pro over the Linux picture. Outside the picture, visionOS handles the pointer. The **✕** button disconnects.

**Clipboard.** Install `wl-clipboard` on Linux. **Send** in the sidebar copies Vision Pro text to Linux; **Receive** copies Linux text to Vision Pro. Neither types or pastes into an app. **Sync clipboard** in the sliders menu shares new text copies both ways until disabled or disconnected. It starts off, including after reconnecting. Copies can include passwords. Only UTF-8 text up to 65,535 bytes transfers. Allow Paste on visionOS if prompted.

**Connection stats** in the sliders menu shows the active link, frame rate, bitrate and stream size in the sidebar. It starts on for Vision Pro. If USB drops and paired Wi-Fi is available, the picture dims with **Reconnecting…** while the session switches links. Screenferry prefers USB again once the cable is back and the two-minute cooldown after a drop has elapsed.

**Only screen.** While a headset shows an extended desktop, the computer's other displays turn off and everything moves to the headset. They come back when the session ends for any reason: the ✕ button, taking the headset off, the tray's **Disconnect**, a lost connection, or the sender stopping. Clear **Turn off other displays while extending** in the headset's tray submenu to keep them on; the same switch turns this on for a tablet. With hyprmoncfg managing the layout, Screenferry applies a temporary profile and returns to yours afterwards. To bring the displays back from the keyboard at any time, bind a key to `host/only.py panic`, for example in `~/.config/hypr/bindings.lua` on Omarchy:

```lua
o.bind("SUPER + CTRL + ALT + BACKSPACE", "Screenferry: turn displays back on", "/usr/bin/python3 /path/to/screenferry/host/only.py panic")
```

#### How direct capture works

When the extended desktop and stream dimensions match, Screenferry can convert the picture on the GPU and write directly into Apple encoder buffers. It sends completed frames immediately and can send pointer updates separately. If needed, it falls back to shared memory or draws the pointer into the video.

At 5K, only the halves that changed need new video. After motion stops, a final pass sharpens text. The headset reports decode time and acknowledges rendered frames so the host can adjust the queue and reduce bitrate under sustained pressure. As conditions improve, the bitrate recovers up to the `--mbps` limit. Scaled captures and software encoding use the standard recorder.

### Checking the setup

**Check setup…** in the tray, or `host/doctor.py` in a terminal, lists what is broken, what costs performance, and what is fine: missing tools, the service, whether a hardware encoder can be opened and how fast it was timed, an iPad or headset that is plugged in but unreachable or untrusted, the Wi-Fi link each paired device falls back on, Wi-Fi power saving, Hyprland animations and blur, each session, and displays left off by a session that ended. The command exits with status 1 when something is broken.

During a Vision Pro session, **Check setup…** reports the frame queue, frames in flight, round-trip delay and jitter. Frame age runs from the host receiving encoded video to the headset acknowledging its render, not to the moment the pixels reach your eyes. Direct capture adds stage timings, changed block area, skipped pictures and an estimate of video bytes avoided. These estimates are not measurements of a second, unoptimized stream.

`host/doctor.py --still` also counts the frames an iPad or headset shows over five seconds. Leave the desktop alone while it runs: more than a few frames a second means something on the desktop repaints all the time.

A running session notes what it is giving up in its tray submenu, for example that it encodes in software or refreshes slower than asked.

### Host sleep

Version 6 and newer viewers keep the screen awake only while displaying a stream. On a static desktop the broker sends a 12-byte heartbeat after three seconds of silence. After ten seconds without data during playback, the viewer releases the decoder and allows normal auto-lock. Startup has a separate 20-second timeout. To resume after sleep, select the computer again or start sharing in the tray. Update the host before installing the new receivers. Earlier receivers use their original protocol.

## Compared with Sunshine and Moonlight

[Sunshine](https://github.com/LizardByte/Sunshine) with a [Moonlight](https://moonlight-stream.org) viewer is the established way to stream a Linux desktop. This compares Screenferry with Sunshine 2026.914 and the Moonlight builds for Apple Vision Pro, as of December 2026.

| | Sunshine + Moonlight | Screenferry |
|---|---|---|
| Made for | Playing games from a PC on almost any device, near or far | A second screen beside the computer |
| Viewers | Moonlight on phones, tablets, TVs, computers and headsets | Android 11+, iPadOS 17+, visionOS 2+ |
| Hardware encoding on Linux | VAAPI, Vulkan Video and NVENC. Not V4L2, so Linux on Apple silicon encodes in software | V4L2 directly on supported Apple silicon or through FFmpeg; software fallback |
| Codecs | H.264, HEVC, AV1 | H.264 |
| Extra desktop | Streams a display that already exists | Creates an output sized for the device and keeps its place in your layout |
| Connection | Network | USB or Wi-Fi; an iPad or headset carries on over the other when one drops |
| Unchanged screen | Repeats frames down to half the stream's rate unless set lower | No new video after settling with direct capture; about one frame per second otherwise |
| Sound | Yes | No |
| Input from the viewer | Keyboard, mouse, game controllers, touch | Touch, pinch and scroll; Bluetooth pointer on Vision Pro |
| Apple Vision Pro | Flat or curved screen | Flat window from Standard to 5K Ultrawide |
| Turning other displays off | Your own commands before and after a stream | Built in |
| License | GPL-3.0 | Apache-2.0 |

Choose Sunshine and Moonlight for games, sound, a computer in another room, or a viewer Screenferry does not have. Choose Screenferry for an extra display on a Linux laptop, above all one with Apple silicon, where it can use the hardware encoder and the cable.

## Sharing the laptop keyboard and trackpad with Vision Pro (experimental)

For a mouse or trackpad already paired with Vision Pro, just enable **Share pointer** in Screenferry's sliders menu. Over the Linux picture, pointer motion, clicks, drags and scrolling go to Linux. Outside it, visionOS handles them.

To use the laptop's built-in input devices instead, the laptop can act as a Bluetooth keyboard and mouse. This needs Omarchy, the stock Arch Bluetooth service, one Bluetooth adapter, a matching pair of built-in input devices, `libinput`, `pkgconf`, a C compiler, `python-dbus` and `python-gobject`.

1. Disconnect Bluetooth accessories first. `tools/share-input start` restarts Bluetooth and temporarily disables the laptop's own Bluetooth input support. Approve the system prompt. Within ten minutes choose the laptop in **Settings → Bluetooth** on Vision Pro. Confirm on the laptop only if the pairing code matches.
2. Check `tools/share-input status` for **2/2** channels. Pairing alone does not forward input.
3. With one Vision Pro desktop open and **Share pointer** enabled, run `tools/share-input auto` and approve forwarding. The trackpad drives the headset pointer. Enter or click the Linux picture to type on Linux. Click outside it or switch window focus to type in visionOS. Simply hiding the pointer does not switch the keyboard. For visionOS keyboard and mouse only, use `tools/share-input share` instead.
4. **Swipe with four fingers** or run `tools/share-input local` to release both devices. Ctrl+Alt+Esc also works while the keyboard is going to visionOS. Automatic sharing ends if the display connection drops. Run `tools/share-input stop` to restore normal Bluetooth service. A Bluetooth disconnect or the eight-hour limit also restores it. Pairing remains until you forget the device.

## Tests and license

Run `python3 -m unittest discover -s tests` from the repository root.

Screenferry is licensed under [Apache 2.0](LICENSE). The bundled Wayland protocol XML files carry their own notices. The capture patches include excerpts from [wf-recorder](https://github.com/ammen99/wf-recorder) under its [MIT license](host/wf-recorder-LICENSE).

Bluetooth sharing adapts the HID descriptor and service record from [iconnect](https://github.com/sakethwithanh/iconnect) under its [MIT license](tools/bt/iconnect-LICENSE).
