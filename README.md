# Screenferry

Extend a Hyprland desktop onto Android tablets and iPads, or mirror an existing monitor over USB or Wi-Fi. The viewers use hardware H.264 decoding and send taps, drags and two-finger scrolling back to the host. All tablet pointers share the Linux cursor.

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

The host limits capture and hardware encoder queues to two buffers each. For Apple AVE streams above 180 million requested pixels per second, the host paces 60 fps requests at 30 fps before conversion to reduce typing lag. The desktop stays at the requested refresh rate. This applies to Android and iPad, including native-size captures. The launcher shows the requested rate.

Screenferry can recover from a compositor resetting an extended output to a different resolution. If capture fails after a reset, the host restores the requested mode and restarts capture while keeping viewers connected. Mirrored displays are never reconfigured. For best results, configure your monitor manager to keep active headless modes on profile changes.

Each physical device gets a stable output name across transports. An existing primary DC-1 retains `DAYLIGHT-DC1` and its Hyprmoncfg layout. New Android outputs use `SCREENFERRY-<model>-<id>`. Existing Hyprmoncfg profiles naming a matching `DAYLIGHT-<model>-<id>` retain that name. A new receiver reports its landscape display mode, checked against hardware decoder support. The host fits the reported landscape dimensions inside 4096×2304 using a single scale factor, then aligns the result for the encoder. The receiver fits the negotiated stream to its screen, and touch uses those displayed bounds.

Select **Apple hardware encoder** for the primary output. Some Apple silicon systems only allow one hardware encode at a time. Choose **Software encoder** when starting a second independent output while hardware is occupied. This runs libx264 on Linux, with hardware decode still required on Android. For the same picture on additional tablets, select **Mirror DAYLIGHT-DC1** (or any already-streaming output). Compatible viewers share the existing encoder regardless of the new viewer's encoder setting. The capture stays alive until its last viewer leaves. A receiver that cannot decode the shared dimensions needs an independent session. Earlier receiver versions use a separate fixed-size compatibility stream.

## Install and run

The host needs Python 3, Hyprland, systemd user services, ADB, and the dependencies to build wf-recorder. The desktop control uses GTK 3, PyGObject and the AyatanaAppIndicator3 introspection bindings. LAN discovery needs avahi-daemon, avahi-browse and avahi-publish-service on Linux, plus multicast DNS between the devices. The installer enables the screenferry-discovery user service for the graphical session. Run `host/build` and `host/install-launcher`. The desktop control defaults to ADB port 5049. Set `ANDROID_ADB_SERVER_PORT` for a different desktop-control server. The command-line sender defaults to 5037.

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

On the same LAN, open Screenferry on the iPad. Select the host under **Choose a computer** and approve the request in the Linux tray, or select **iPad → Connect over Wi-Fi** directly in the tray. To switch an active USB session to Wi-Fi, disconnect it first. Both routes share the iPad’s output and layout. Bonjour advertises the computer as `_sfr-ipad._tcp`; the host listens on TCP 47834. If the host firewall filters inbound connections, allow that port from the tablet’s LAN.

### Apple Vision Pro over USB

The visionOS 2+ receiver is the iPad receiver built for Apple Vision Pro with `PLATFORM=visionos ipados/build`. Sign it with a development profile for `com.muness.screenferry` that includes the headset, and turn on Developer Mode on the headset before installing.

The desktop appears in a resizable window that takes the stream's shape. The picture is inset so the window's rounded corners do not cut it off. The controls sit in a strip beside the picture, so they never cover the desktop: the sliders button opens the **Resolution** menu and the ✕ button disconnects. Native is 2240×1260, shown unscaled. Use the computer's own keyboard and pointer. Pinch and drag to scroll what you are looking at; **Pinch and drag to scroll** in the Resolution menu turns that off. **Pinch to click** in the same menu lets a look-and-pinch click; it is off by default so that typing cannot click.

With the headset or iPad both plugged in and linked over Wi-Fi, the display uses USB and carries on over Wi-Fi if the cable drops or is unplugged. It returns to USB when the cable is back, no sooner than two minutes after a drop. The picture dims with **Reconnecting…** for the second or so a change takes. Closing the app or pressing ✕ ends the display at once instead. **Connection stats** in the Resolution menu shows the link in use, frames per second, bit rate, and stream size; it starts on for the headset, where it sits in the control strip.

**Only screen.** While a headset shows an extended desktop, the computer's other displays turn off and everything moves to the headset. They come back when the session ends for any reason: the ✕ button, taking the headset off, the tray's **Disconnect**, a lost connection, or the sender stopping. Clear **Turn off other displays while extending** in the headset's tray submenu to keep them on; the same switch turns this on for a tablet. With hyprmoncfg managing the layout, Screenferry applies a temporary profile and returns to yours afterwards. To bring the displays back from the keyboard at any time, bind a key to `host/only.py panic`, for example in `~/.config/hypr/bindings.lua` on Omarchy:

```lua
o.bind("SUPER + CTRL + ALT + BACKSPACE", "Screenferry: turn displays back on", "/usr/bin/python3 /path/to/screenferry/host/only.py panic")
```

USB needs the Developer Strap and a usbmuxd newer than release 1.1.1, which does not recognize Apple Vision Pro. The headset is only visible over USB while it is awake. Once it is paired with the computer and Screenferry is open, it appears in the tray and launcher like an iPad.

### Host sleep

Version 6 viewers keep the screen awake only while displaying a stream. On a static desktop the broker sends a 12-byte heartbeat after three seconds of silence. After ten seconds without data during playback, the viewer releases the decoder and allows normal auto-lock. Startup has a separate 20-second timeout. To resume after sleep, select the computer again or start sharing in the tray. Update the host before installing the new receivers. Earlier receivers use their original protocol.

## Tests and license

Run `python3 -m unittest discover -s tests` from the repository root.

Screenferry is licensed under [Apache 2.0](LICENSE). The bundled Wayland protocol XML files carry their own notices. The capture patches include excerpts from [wf-recorder](https://github.com/ammen99/wf-recorder) under its [MIT license](host/wf-recorder-LICENSE).
