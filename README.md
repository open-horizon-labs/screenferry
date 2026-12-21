# <img src="assets/screenferry.svg" width="56" align="center" alt=""> Screenferry

Use a tablet as a second monitor, or put your Linux windows around you in Apple Vision Pro. Screenferry currently targets **Hyprland on Apple silicon Macs running Linux**. It uses the Mac’s hardware video encoder when available and connects over USB or local Wi-Fi. Audio stays on the computer.

[Tablet as a monitor](#tablet-as-a-monitor) · [Spatial Workspace on Vision Pro](#spatial-workspace-on-vision-pro) · [Setup](#setup)

![Screenferry’s workspace between Chrome and a Linux terminal, captured on Apple Vision Pro](assets/spatial-workspace.png)

## Tablet as a monitor

Keep your editor on the laptop and move the browser to an Android tablet or iPad. **Extend** gives the tablet its own Hyprland workspace. **Mirror** shows someone else what’s on your screen. You can use more than one tablet.

After [setup](#setup), plug in the tablet, open **Screenferry** on Linux, select the tablet and choose **Extend desktop** or **Mirror display**. Arrange it like any other monitor. Tap to click, drag with two fingers to scroll, or keep using the laptop’s keyboard and trackpad.

### Which would I use?

| If you want… | Choose |
|---|---|
| A separate Hyprland workspace on Android or iPad, even without Wi-Fi | **Screenferry** |
| An iPad as a second display while running macOS | [Apple Sidecar](https://support.apple.com/en-us/102597) |
| A browser-based drawing tablet with stylus input | [Weylus](https://github.com/H-M-H/Weylus) |
| Remote access to an existing Wayland display from a VNC client | [wayvnc](https://github.com/any1/wayvnc) |

## Spatial Workspace on Vision Pro

Connect to **Spatial Workspace** to bring individual Linux windows into the room. You don’t need an open desktop. For one big screen, choose **Open Desktop**. **Desktop → Close Desktop** leaves your individual windows and the connection running.

For two apps side by side, open the **gear** above Desktop and choose **Shape → Wide**. Turn on **Fit Desktop to window** to make Linux reflow when you resize Desktop. Leave it off to magnify the same layout. The laptop display turns off by default while extending to the headset. You can change that in the Linux tray.

**Spatial Workspace** is experimental. Place individual Linux windows alongside native visionOS apps. Make a browser window wider in space and the page reflows on Linux.

![A native visionOS calculator between a Linux browser and terminal, captured on Apple Vision Pro](assets/linux-and-visionos.png)

### Move apps between the desktop and your space

Press **Super+P** to open **Spatial Workspace**. Or select the **app icon** above a Linux window to reveal its controls, then choose the **grid**.

| Windows | New Window |
|---|---|
| ![Tern and Chrome in space, with a second Tern window available to bring here](assets/workspace-windows.png) | ![Searchable grid of installed Linux apps, including 1Password, ChatGPT and Claude](assets/workspace-grid.png) |

*Spatial Workspace in the iPad simulator with example windows and a Linux app catalog.*

- **Windows:** Select a window **In Space** to focus it. Choose **Bring Here** to move a running window into space or **Put Away** to return it to Linux without quitting. Search by app or title and press **Return** to prefer an existing window.
- **New Window:** Browse the grid or search installed apps. Pick an icon again for another window if the app supports it. **Super+Space** stays your Linux launcher.
- In **Workspace Settings**, turn off **Open new Linux windows in space** to leave future windows on Linux. The windows already in space stay put. **Put All Away** returns them together.
- **Clipboard** sends or receives text once. **Workspace Settings** controls clipboard sync, pinch gestures, pointer sharing, stream resolution, connection stats and **Disconnect**.
- **×** puts a window away. **Super+W** on Omarchy closes the Linux window.

When you disconnect, Screenferry returns windows to their original Linux workspaces. New apps go to the workspace you were using when you connected.

Select **Curve → Auto** above an app or Desktop to keep small windows flat and bend wider ones as you resize. Or pick **Flat**, **60°**, **90°** or **120°**. For finer control on Desktop, choose **Manual** under the gear and adjust **Depth**.

The desktop and up to eight app windows share one video stream. At 100% resolution, Screenferry uses spare encoder capacity for extra window space without changing your Linux desktop size. Once you run out of pixels, making a window bigger enlarges its contents.

### Move the pointer between windows

Place Terminal above Chrome and pause. Move the pointer up through the top edge of Chrome with your mouse or trackpad and it enters Terminal. Move Terminal to the right instead, and the pointer crosses through Chrome’s right edge. On visionOS 26 or later, Screenferry automatically rearranges Hyprland’s virtual monitors to match.

With two or more Linux windows visible (including Desktop), press **Super+P** and choose **Arrangement** to see the map. The pointer crosses where edges touch on the map, even if you’ve left space between the windows in the room. Turn off **Follow windows** to keep the current layout.

![Arrangement preview: Terminal above Chrome with Desktop open on the left, and the same two apps after closing Desktop on the right](assets/arrangement.png)

The map follows the remaining apps when you close Desktop. **Super+Shift+P** opens or focuses Desktop without moving your apps. Both shortcuts work while a Screenferry display has focus and the keys are available. If disconnected, open Screenferry from Home View to reconnect.

### Which would I use in the headset?

| If you want… | Choose |
|---|---|
| A wide or curved Hyprland desktop, or individual Linux windows alongside visionOS apps | **Screenferry** |
| Your macOS desktop with Apple’s built-in keyboard and pointer sharing | [Mac Virtual Display](https://support.apple.com/en-us/118521) |
| Games, audio and controller input from a networked PC | [Sunshine](https://github.com/LizardByte/Sunshine) with a [Moonlight visionOS client](https://github.com/RikuKunMS2/moonlight-ios-vision) |

## Setup

Build from source. For iPad or Vision Pro, you’ll also need macOS and Xcode to sign the receiver. Vision Pro needs a Developer Strap for the first USB pairing.

**Linux host.** From the checkout, run:

```sh
host/build
host/install-launcher
host/doctor.py
```

Keep the checkout in place. The launcher and discovery service run from it.

| Receiver | First connection |
|---|---|
| Android 11+ | Run `android/build` with the Android SDK. Enable USB debugging and authorize the computer. The Linux launcher installs the APK if missing. For Wi-Fi, use **Find Wi-Fi tablet…** and Android’s **Wireless debugging** pairing code. |
| iPadOS 17+ | On macOS, run `ipados/build`, sign and install the app. Pair over USB using `libimobiledevice` and `usbmuxd` on Linux. |
| visionOS 2+ | On macOS, run `PLATFORM=visionos ipados/build`, sign and install the app. Pair over USB with the Developer Strap and a Vision Pro–compatible `usbmuxd` newer than 1.1.1. |

On either Apple device, open Screenferry and allow **Local Network** during the first trusted USB connection. Select the device in the Linux tray. Once paired, you can unplug and keep working over Wi-Fi.

To skip the Linux prompt on future requests, check **Always allow this device to connect** before sharing. This applies only to that pairing and display mode. To undo it, choose **Ask before connecting again** in the Screenferry tray menu.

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
