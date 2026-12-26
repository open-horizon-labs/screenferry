# <img src="assets/screenferry.svg" width="56" align="center" alt=""> Screenferry

Use a tablet as a second monitor, place Hyprland windows around you in Apple Vision Pro, or control a remote desktop from a Linux laptop. Tablet and Vision Pro sharing targets **Hyprland on Apple silicon Macs** over USB or local Wi-Fi.

[Tablet as a monitor](#tablet-as-a-monitor) · [Spatial Workspace on Vision Pro](#spatial-workspace-on-vision-pro) · [Setup](#setup)

![Screenferry’s workspace between Chrome and a Linux terminal, captured on Apple Vision Pro](assets/spatial-workspace.png)

## Tablet as a monitor

Keep your editor on the laptop and move the browser to an Android tablet or iPad. You can use more than one tablet.

After [setup](#setup), select the tablet in **Screenferry** on Linux, or tap your computer on a paired iPad. Choose the mode on whichever device you start from:

- **Send apps:** Pick open windows or launch apps. One fills the tablet; Hyprland tiles several. Disconnect to bring them back. The tablet shows everything that appears on its dedicated display, including pop-ups.
- **Extend desktop:** Give the tablet its own Hyprland workspace.
- **Mirror display:** Show the same screen on both devices.

Starting **Send apps** on iPad opens the window picker. Tap **Apps** to reopen it, or **Manage apps** on Linux. **Bring Here** and **Put Away** change the selection without disconnecting.

On iPad, put Screenferry beside a native app. Resize its window and Hyprland reflows the Linux apps to fit. A mirrored display keeps its original layout.

Tap to click, drag with two fingers to scroll, or use the laptop’s keyboard and trackpad.

### Which would I use?

| If you want… | Choose |
|---|---|
| A separate Hyprland workspace on Android or iPad, even without Wi-Fi | **Screenferry** |
| An iPad as a second display while running macOS | [Apple Sidecar](https://support.apple.com/en-us/102597) |
| A browser-based drawing tablet with stylus input | [Weylus](https://github.com/H-M-H/Weylus) |
| Remote access to an existing Wayland display from a VNC client | [wayvnc](https://github.com/any1/wayvnc) |

## Spatial Workspace on Vision Pro

Place up to eight Linux windows alongside native visionOS apps. Widen a browser window in space and the page reflows on Linux. You don’t need to open the whole desktop.

![A native visionOS calculator between a Linux browser and terminal, captured on Apple Vision Pro](assets/linux-and-visionos.png)

Prefer one big screen? Choose **Open Desktop**. On any window, **Curve → Auto** keeps small windows flat and curves wider ones as you resize.

### Bring a window into space

Press **Super+P** to open **Spatial Workspace**, or select the **app icon** above a Linux window and choose the **grid**.

| Windows | New Window |
|---|---|
| ![Tern and Chrome in space, with a second Tern window available to bring here](assets/workspace-windows.png) | ![Searchable grid of installed Linux apps, including 1Password, ChatGPT and Claude](assets/workspace-grid.png) |

*Spatial Workspace in the iPad simulator.*

- **Windows:** Choose **Bring Here** for a running window. **Put Away** returns it to Linux without quitting the app.
- **New Window:** Search or pick an app from the grid. Pick it again to open another window if the app supports it.

When you disconnect, Screenferry returns windows to their original Linux workspaces.

### Move the pointer between windows

On visionOS 26 or later, Screenferry arranges Hyprland’s monitors to match your windows in space. Place Terminal above Chrome and move the pointer through Chrome’s top edge to enter Terminal.

With two or more Linux windows visible, press **Super+P** and choose **Arrangement** to see where the pointer crosses.

![Arrangement preview: Terminal above Chrome with Desktop open on the left, and the same two apps after closing Desktop on the right](assets/arrangement.png)

### Which would I use in the headset?

| If you want… | Choose |
|---|---|
| A wide or curved Hyprland desktop, or individual Linux windows alongside visionOS apps | **Screenferry** |
| Your macOS desktop with Apple’s built-in keyboard and pointer sharing | [Mac Virtual Display](https://support.apple.com/en-us/118521) |
| Games, audio and controller input from a networked PC | [Sunshine](https://github.com/LizardByte/Sunshine) with a [Moonlight visionOS client](https://github.com/RikuKunMS2/moonlight-ios-vision) |

## Setup

Build from source. For iPad or Vision Pro, you’ll also need macOS and Xcode to sign the receiver.

**Linux host.** From the checkout, run:

```sh
host/build
host/install-launcher
host/doctor.py
```

If your launcher still opens the old send-only app, run `host/build-receiver` and `host/install-launcher --launcher-only` from the current checkout. This updates the viewer and launcher without changing the SSH helper or discovery service.

Keep the checkout in place. The launcher and discovery service run from it.

| Receiver | First connection |
|---|---|
| Android tablet | Run `android/build` with the Android SDK. Enable USB debugging and authorize the computer. The Linux launcher installs the APK if missing. For Wi-Fi, use **Find Wi-Fi tablet…** and Android’s **Wireless debugging** pairing code. |
| iPad | On macOS, run `ipados/build`, sign and install the app. Pair over USB using `libimobiledevice` and `usbmuxd` on Linux. |
| Vision Pro | On macOS, run `PLATFORM=visionos ipados/build`, sign and install the app. USB pairing requires a **Developer Strap** and a build of `usbmuxd` that supports Vision Pro. |

On iPad or Vision Pro, open Screenferry and allow **Local Network** while connected over USB. Select the device in the Linux tray and approve the connection. Once paired, you can unplug and keep working over Wi-Fi.

When you extend to Vision Pro, the laptop display turns off by default. For individual app windows, see **Enable Spatial Workspace on Vision Pro** below.

<details>
<summary>Build requirements</summary>

- **Linux:** Python 3, systemd user services, GTK 3, PyGObject, Ayatana AppIndicator, ADB and the [wf-recorder build dependencies](https://github.com/ammen99/wf-recorder). Enable Avahi for Wi-Fi discovery.
- **Android:** Set `ANDROID_JAR` to a platform 33+ `android.jar` and `BUILD_TOOLS` to the SDK build-tools directory. On ARM Linux, point `AAPT2` at a native `aapt2`.
- **Direct hardware capture:** Recent Wayland protocols, GBM, EGL, OpenGL ES, libdrm, libswscale, libavcodec and xxHash. `host/build` reports if direct capture is unavailable.

</details>

<details>
<summary>Enable Spatial Workspace on Vision Pro</summary>

The regular headset desktop needs no plugin. Separate app windows require the v9 receiver, the v2 Aquamarine plugin and direct Apple hardware encoding. Update the host first.

> **Use only with a trusted headset.** This mode shows private windows, including password prompts, and lets the headset launch apps as your Linux user. The plugin runs inside Hyprland. Build it against matching headers and rebuild after compositor updates.

```sh
host/build-aquamarine
hyprctl plugin load "$PWD/build/screenferry-aquamarine.so"
```

While disconnected, select **Aquamarine extension · show private windows** in the headset’s tray menu, then reconnect. To switch back, disconnect and clear that option. Loading the plugin lasts for this Hyprland session.

</details>

**Having trouble?** Choose **Check setup…** in the tray. If the laptop screen stays off after disconnecting, run `host/only.py panic`.

## License

[Apache 2.0](LICENSE). The Wayland protocols carry their own notices. Parts of the capture and Bluetooth code come from [wf-recorder](host/wf-recorder-LICENSE) and [iconnect](tools/bt/iconnect-LICENSE), both MIT-licensed.
