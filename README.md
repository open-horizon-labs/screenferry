# <img src="assets/screenferry.svg" width="56" align="center" alt=""> Screenferry

Keep your apps on the computer that runs them. Use Screenferry to choose where you see them, how you control them and which devices handle the call. Share one window, a whole desktop or the console of a physical computer through **KVMferry**.

For example, put a Windows VM’s desktop on an iPad, use a Surface Duo as the touchpad and join the call from Windows using an iPhone’s camera, microphone and speaker. Closing the iPad viewer leaves the phone’s audio connected.

![Screenferry routes: a Duo and iPhone provide input to a Windows VM displayed on iPad; Windows and Mac windows open on Linux, and Hyprland windows on Vision Pro; a NanoKVM carries a physical computer’s video to Linux and returns keyboard and mouse input.](assets/device-routes.svg)

Follow the arrows to see what each device sends. Choose only the connections you need. The [three-device example](#private-fleet-workspaces) uses a Windows VM set up for camera and audio. The iPad shows the whole desktop. To see just the WorkSpaces window, open it on a Linux receiver.

## What do you want to do?

- **Bring one app here.** [Open a Windows or Mac window](#open-just-one-application-window) beside local apps on Linux, or [place Linux windows around you](#spatial-workspace-on-vision-pro) on Vision Pro.
- **Add a screen.** [Extend or mirror a Linux desktop](#tablet-as-a-monitor) on Android or iPad. Away from home, [connect to a private workspace](#private-fleet-workspaces) over Tailscale.
- **Reach a physical computer.** [KVMferry](#reach-a-physical-computer-with-kvmferry) lets you see its HDMI output and send USB keyboard and mouse input through a NanoKVM or NanoKVM Go. Install nothing on the computer you control.
- **Watch an agent work.** [Follow a Windows or Mac app](#watch-an-agent) on Linux, take control when needed, then hand it back.
- **Leave the screen where it is.** [Share devices with Mediaferry or transfer an item with Clipferry](#without-a-shared-screen). You can also [control an existing screen](#receive-on-linux) without receiving video.
- **Read colored text.** [Text clarity](#keep-fine-colored-text-sharp) preserves color on thin strokes in Windows apps and VM desktops on Linux.
- **Work over a phone hotspot.** [Low bandwidth](#work-over-a-phone-hotspot) trades motion for lower video traffic while keeping text at its original resolution.

[Set up Screenferry](#setup) · [Ask an agent to install it](#ask-an-agent-to-install-screenferry) · [Receive on Linux](#receive-on-linux) · [Connect an agent](#give-an-agent-its-own-connection)

## Tablet as a monitor

Keep your editor on the laptop and move the browser to an Android tablet or iPad. You can use more than one tablet. For local sharing with tablets and Vision Pro, use **Hyprland on an Apple silicon Mac** over USB or local Wi-Fi.

After [setup](#setup), select the tablet in **Screenferry** on Linux. You can also start from a paired iPad or choose **Send apps** or **Extend desktop** beside your computer’s name on Android. Approve app access on Linux when prompted.

- **Send apps:** Pick open windows or launch apps. One fills the tablet; Hyprland tiles several. Disconnect to bring them back. The tablet shows everything that appears on its dedicated display, including pop-ups.
- **Extend desktop:** Give the tablet its own Hyprland workspace.
- **Mirror display:** Show the same screen on both devices.

Starting **Send apps** on the tablet opens the window picker. Tap **Apps** to reopen it, or **Manage apps** on Linux. **Bring Here** and **Put Away** change the selection without disconnecting. Put away the last window to pause the picture until you choose another.

Use Android split screen or iPad multitasking to put Screenferry beside a native app. Resize its window and Hyprland reflows the Linux apps to fit. A mirrored display keeps its original layout.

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

![Screenferry’s workspace between Chrome and a Linux terminal, captured on Apple Vision Pro](assets/spatial-workspace.png)

![A native visionOS calculator between a Linux browser and terminal, captured on Apple Vision Pro](assets/linux-and-visionos.png)

Prefer one big screen? Choose **Open Desktop**. On any window, **Curve → Auto** keeps small windows flat and curves wider ones as you resize.

To use a remote Linux computer, choose **Spatial Workspace via Tailscale**. Check the computer and workspace, then choose **Connect without Input** or **Connect with Input** for pinch and trackpad control. A workspace link never connects on its own or replaces an open session. Windows links don’t open a spatial desktop.

The fleet window picker shows only windows on your spatial display’s active workspaces. Disconnecting a tablet leaves its apps running without bringing them into the headset.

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

Screenferry uses window positions from visionOS to arrange Hyprland’s monitors. Place Terminal above Chrome and move the pointer through Chrome’s top edge to enter Terminal.

With two or more Linux windows visible, press **Super+P** and choose **Arrangement** to see where the pointer crosses.

![Arrangement preview: Terminal above Chrome with Desktop open on the left, and the same two apps after closing Desktop on the right](assets/arrangement.png)

### Which would I use in the headset?

| If you want… | Choose |
|---|---|
| A wide or curved Hyprland desktop, or individual Linux windows alongside visionOS apps | **Screenferry** |
| Your macOS desktop with Apple’s built-in keyboard and pointer sharing | [Mac Virtual Display](https://support.apple.com/en-us/118521) |
| Games, audio and controller input from a networked PC | [Sunshine](https://github.com/LizardByte/Sunshine) with a [Moonlight visionOS client](https://github.com/RikuKunMS2/moonlight-ios-vision) |

## Without a shared screen

`host/install-launcher` installs three Linux app entries. **Screenferry** handles displays, windows and focused keyboard and pointer input. The other two tools work even when Screenferry is closed. None starts sharing when you open it.

**Mediaferry** — Choose a Linux workspace or Windows VM, enter the host’s MagicDNS name and workspace ID, then scan devices. For a [physical computer](#reach-a-physical-computer-with-kvmferry), enable USB media on the KVM first. Send a microphone or camera, play the remote sound here, or combine them. Closing a viewer doesn’t stop the call.

Click **Hide** (or close the window while live) to keep sharing in the background. Reopen or stop sharing from the Screenferry tray menu or `mediaferry.py --show`/`--stop`. The next scan restores saved device choices for that workspace.

Workspace audio negotiates Opus VoIP with raw PCM fallback. Camera encoding uses host-native resolutions and pauses capture when nothing on the remote host is reading the camera. Registering BlurCam doesn’t share it. Call recording is a separate choice.

**Clipferry** — Transfer one item on demand. No screen or keyboard grant is needed for standalone transfers; only the viewer’s keyboard shortcuts require keyboard access.

- **Windows:** Pick a mapped guest (see `clipboard.toml` below) to **Send clipboard text once** or **Receive from Windows** on demand. The signed-in broker must be unlocked. Sending replaces the guest clipboard without typing or pasting; receiving pulls up to 1 MiB of UTF-8 text to your local clipboard.
- **Linux:** On the destination, run `host/install-launcher` once to install the SSH helper, then choose **Receive here from Linux → Wait for text**. On the sender, enter the trusted SSH host. The receiver has 60 seconds to check the SSH source and byte count and approve replacement. Requires `wl-copy` on the receiver. No retry or offline queue. Linux and Windows accept up to 1 MiB of UTF-8 text.
- **iPhone:** With a compatible Flux daemon and an already paired, push-enabled iPhone, offer up to 256 KiB and tap **Copy** there. Flux keeps its own history and may queue an offer for up to 15 minutes. Queued or sent does not mean copied.

**PNG images and files:** Update both ends first. On Linux, choose **Receive PNG** or **Receive file** and approve the source and size. The receiver picks the new filename; existing files are never replaced. PNG transfers use the Wayland clipboard (up to 32 MiB). Files up to 1 GiB travel over SSH between Linux machines only. For command-line use, arm one receive with the sender’s SSH source IP, then send from the other machine:

```sh
clipferry receive-file /absolute/new-path --from SOURCE_IP
clipferry send-file TRUSTED_SSH_HOST /absolute/source
```

For an image, use `receive-image --from SOURCE_IP` and `send-image TRUSTED_SSH_HOST` without paths. A mapped Windows guest can send or receive a registered PNG clipboard item with `clipferry receive-image-from-windows HOST WORKSPACE` or `clipferry send-image-to-windows HOST WORKSPACE`. Accept the incoming image on the unlocked Windows desktop. Neither operation sends keystrokes.

The time limits apply to the transfer, not clipboard contents after acceptance. Clipferry does not change the settings of any other clipboard manager.

## Receive on Linux

Open **Screenferry → Receive** on the laptop. Under **Session**, select **Linux fleet workspace over Tailscale** or **Windows fleet VM over Tailscale**. Enter the host’s full MagicDNS name and workspace ID, or select a suggested destination. Choose how to use this computer:

- **Display on this computer** opens a viewer. Keyboard, mouse, and Clipferry (`Ctrl+Shift+V` paste + `Ctrl+C`/`Ctrl+Shift+C`/`Ctrl+X` copy sync) default on when supported by the selected target; uncheck any you don’t want. Plain `Ctrl+V` stays native to Windows unless you opt in. An open viewer does not inhibit your local screensaver or display sleep.
- **Keyboard for an existing screen** opens no video. Choose a screen, then **Start sending keys**. Switching windows stops sharing and releases held keys. For Linux, leave keyboard sharing off on the destination display and focus the app there first. A spatial workspace isn’t a keyboard destination.
- **Pointer for an existing screen** lets you click, drag, right-click and scroll inside a local pad. Choose the destination and click **Start pointing**. Each corner maps to the same corner of the remote screen. No video opens and your mouse works normally outside the pad. Press **Esc** or switch windows to stop. If the screen reconnects, refresh and select it again.

Under **Local devices**, choose where sound and video go. **Microphone to Windows** sends a local input to the VM. **Windows sound here** plays the VM on a local output. **Camera to Windows** or **Camera to Linux** requires a camera route on the host. Choose **Scan devices**, pick an input, output or camera, then **Start sharing**. All start off. The panel shows which devices are selected and which are live. Close the viewer without dropping the call, or choose **Stop sharing** without closing the viewer. If a device disappears, Screenferry won’t switch to a default.

If a webcam exposes multiple sensors with the same PipeWire name, **Camera to Windows** lists them separately. For a Logitech BRIO, choose **Color** for video calls. **Grayscale** sends the smaller image at its native size with black borders. If the selected sensor is replaced or disconnected, scan and select it again. Mediaferry won’t substitute the other sensor.

**Register BlurCam** saves the local virtual camera as a preferred provider. It does not open the camera or grant access. In **BlurCam settings…**, choose a physical camera or **Off**, adjust background blur and supported BRIO zoom (`v4l2-ctl`), then **Apply**. Changes affect every local app using BlurCam. **Preview BlurCam** opens the local feed in `ffplay` without starting a share. Scan devices and select **BlurCam (registered)** to send it.

For Windows clipboard shortcuts, keep **Keyboard** and **Clipferry: send text to Windows** enabled. Choose the paste shortcut mode in Receive (`Ctrl+Shift+V` standard Windows paste, `Ctrl+Shift+V` keeping Shift for browser terminals, `Ctrl+Alt+V` load-only keeping `Ctrl+V` and `Ctrl+Shift+V` native, or `Ctrl+V` from this computer). **Ctrl+C**, **Ctrl+Shift+C**, and **Ctrl+X** inside the focused Windows viewer sync copied Windows text back to your Linux clipboard. **Check paste** tests the configured guest without copying text. The fleet mapping in `~/.config/screenferry/clipboard.toml` uses the exact MagicDNS host and workspace, for example `["machine.tailnet.ts.net"]` with `"desk" = "my-windows-guest"` on the next line. The alias must reach that same Windows guest. A suggestion never supplies a clipboard route.

If a suggestion expires before you start sharing, choose it again or enter the destination manually. An open viewer keeps its destination, and an active call keeps its own **Stop sharing** control.

### Open just one application window

In **Receive → Session**, choose **Windows application window** or **macOS application window**. Enter the fleet host’s MagicDNS name and workspace ID, or check **Connect directly to the guest over SSH** and enter the signed-in guest’s SSH alias. Choose **Find windows**, pick a window, then **Open window**. Repeat for another app. Each viewer has its own **Disconnect** button. Neither takes a display away from an existing viewer.

Already viewing a desktop? Reopen **Screenferry → Receive → Open an app window**. The desktop stays connected. For a Windows VM over SSH, enter the guest’s own SSH alias. Each app starts view-only, even if you control the desktop. Disconnecting the desktop leaves the apps open.

Use **Hide controls** to get the launcher out of the way without stopping your viewers. Reopen Screenferry to manage them. The controls return when the last viewer closes.

If a Windows workspace only offers a desktop, choose **Connect directly to the guest over SSH**. In **SSH guest**, type the Windows alias or select one from your local Clipferry mappings. Selecting a name doesn’t connect or share your clipboard. **Find windows** contacts that guest.

On Windows, you can keep viewers open for apps on different virtual desktops. **Find windows** labels a window **[Desktop 2]** when Screenferry verifies it’s on that inactive desktop. Listing windows, opening or reconnecting a viewer, and viewing without control don’t switch desktops. Both viewers stay connected across a desktop switch, though an app may stop drawing while it’s in the background.

Choose keyboard and mouse separately for each window. **Click or type in a shared Windows app to take control.** The first click or keystroke goes to that app once control is granted. This can switch the Windows desktop, which other viewers can see. Hovering, switching local tiles or using Auto Fit alone won’t take control.

For a borderless Horizon session, **Fit Window** centers the session under Horizon’s drop-down toolbar. The app stream can show the toolbar when it fits inside the session. Other windows and the full Windows desktop stay separate.

**Passing control between windows or devices.** Only one app viewer has control at a time. Taking control releases held keys and buttons in the previous viewer, even on another device. Use **Take control** on the strip to activate a window without clicking inside it. The same button becomes **Release control**. Other windows keep streaming.

**You have control** identifies the input owner. On updated Windows app connections, **Click blocked** means Windows forwarding rejected the press. **Click unconfirmed** means no result arrived within two seconds. Check the field before retrying; reconnect if it persists. A confirmed press clears the warning, but doesn’t prove the app acted on it.

**Find windows** includes minimized windows. Choosing one for interactive use restores it without switching desktops. Listing alone never restores a window.

Update the viewer, fleet listener and Windows broker together for per-window control. Full desktops and older viewers with input can’t be preempted; disconnect them or reconnect view-only first. Direct SSH connections don’t use this gateway.

Drag the grip to the top or bottom edge, or click it to switch edges. **Unpin** hides the bar when you move away. Hover over the small handle to bring it back, or choose **Pin** to keep it visible.

- **Fit Window** resizes the Windows app once to the viewer’s available pixels, leaving room for a pinned strip. With mouse input enabled, clicking **Fit Window** takes control if needed and resizes only after the grant. Some apps restrict their size.
- Click the percentage beside **Fit Window** (**Fit** on narrow viewers) to cycle **100% → 75% → 50% → 100%**. Then click **Fit Window**, or let **Auto Fit** apply the change. Each viewer starts at 100%. Lower percentages reduce both dimensions in proportion, leaving the local viewer and Windows display unchanged. On supported GPUs, the viewer automatically uses a sharper filter when enlarging the app. Choose 100% for the most detail. If the result is below 320×240, increase the percentage or enlarge the viewer.
- **Auto Fit** is off by default. Turn it on in each viewer you want to follow your layout. After you finish resizing, maximizing or moving between displays, each visible tile fits its own app, including unfocused tiles. This doesn’t take control, switch Windows desktops or change the Windows display resolution. Auto Fit always stays within the Windows work area.
- **Oversize** is off by default. Check it, then click **Fit Window** to let the app extend past the Windows desktop without changing the display resolution. **You can see off-screen areas but can’t click them.** Uncheck it and click **Fit Window** again to fit within the Windows work area.
- **Amazon WorkSpaces and Omnissa Horizon** stay inside the clickable Windows work area even with Oversize checked. If the viewer is larger, Screenferry scales the picture and pointer together. For more native pixels, increase the Windows display resolution first, then fit the app.
- **Type clipboard** sends keystrokes with a 30 ms pause between characters. It doesn’t change the remote clipboard, require Clipferry, or press Enter. Check the focused field and keyboard control before clicking. Use a US keyboard layout with Caps Lock off. The entire item must be printable ASCII, at most 256 characters, with no tabs or line breaks. Press Esc or switch away to stop. As with physical typing, the remote field can change during entry.
- **Send clipboard** copies one text or PNG item to the mapped Windows clipboard. It requires keyboard control and a Clipferry mapping, but not automatic sync. Accept a PNG in Windows. Nothing is typed; paste in the intended field yourself.
- **Mediaferry** opens device settings. Opening the panel doesn’t start sharing a microphone, speaker or camera.

Automatic switching is enabled on Windows 11 builds 26200 and 26300. On other builds, or if Screenferry can’t verify the destination, switch desktops inside Windows before controlling the app. Uncheck both keyboard and mouse for view only. Protected apps may refuse capture. There’s no desktop fallback.

**Diagnosing typing delay.** For a short Text Clarity test, create a private `screenferry-timing` directory under `$XDG_RUNTIME_DIR` on the viewer and fleet host (mode `0700`), and a `Screenferry\timing` directory under `%LOCALAPPDATA%` on Windows. Create an empty `arm` file in each directory immediately before opening the app viewer. Only new attachments participate. Use spaced taps in an empty field and avoid sensitive work: the logs contain key-down times, frame timing, sizes and identifiers, not key values, titles or images. Remove `arm` on all three machines to stop recording; it expires after five minutes. Delete the logs after analysis.

Match the Windows and filter logs by delta sequence and compressed size, then match the filter’s encoding timestamp (low 48 bits) to the viewer’s presented frame tag. Calculate elapsed microseconds **within each machine**, not between their clocks. A blinking cursor or animation can change a frame without displaying a keystroke.

Test the first key after a pause separately from steady typing. On Windows 11 and later, the updated Windows broker requests a few compositor ticks after a pause when the shared window uses Microsoft Basic Render Driver for capture. No viewer update or VM setting is needed. Confirm the letter actually appeared: the first frame received after a key can still show the previous text.

**To start a Windows app**, choose **Find apps**, search the signed-in user’s Start menu, and choose **Start or open app**. No manual app list is needed. Screenferry reuses a matching window, restores a minimized one, or asks Windows to start the app. If several windows match, choose one. If the app takes a while to appear or replaces its sign-in window, choose **Find windows** again.

For fleet access the host needs an explicit route to each signed-in guest with an updated Screenferry host. Use the guest’s SSH alias, **not** its hypervisor. Set only the routes you use in the tailnet listener configuration:

```toml
[applications]
windows = "windows-guest"
macos = "mac-guest"
```

From the terminal, `python3 host/receiver.py --fleet --target windows HOST WORKSPACE --list-windows` lists windows. Replace `--list-windows` with `--window ID` to open one. For direct SSH, omit `--fleet` and `WORKSPACE` and supply the guest as `HOST`.

For installed Windows apps, use `--list-apps` instead. Pass a returned ID to `--launch-app ID` within two minutes. It prints matching windows; use a **window** ID with `--window` to connect. Launch IDs are single-use. Only the Windows guest resolves the installed entry; you cannot supply a path or command line. Update the Windows guest broker and relay together, and the fleet listener if using a fleet route. A restricted guest SSH dispatcher must permit `screenferry-accessibility.exe --list-apps` and `screenferry-accessibility.exe --launch-app` with one 32-character lowercase hexadecimal ID.

A hidden **fleet** viewer keeps its selected display or app. It stops drawing and reporting pictures as shown, but still receives video and checks for disconnects. Returning shows the latest picture on the same connection. Close the viewer to stop the stream entirely.

### Watch an agent

Use this when an [agent connected through Screenferry](#give-an-agent-its-own-connection) is working in a Windows or Mac app. You need a fleet connection, not direct SSH. The handoff applies to that guest’s Screenferry controls, not other ways of accessing the computer.

1. **Watch.** For an agent session, use `--show ID` instead of `--window ID` on the command line. The viewer starts without clipboard, keyboard or mouse access. An older host won’t silently switch to ordinary sharing.
2. **Take control.** Press **F8** in the viewer. Wait for **You have control** before typing. Screenferry pauses the agent’s input.
3. **Hand back.** Press **F9** to release input and let the agent continue. Switching focus disarms your input but doesn’t hand back control.

If you disconnect while in control, the agent stays paused. Reopen the same window from the same device and press **F8** to resume control or **F9** to hand it back.

If the guest window itself closed, use the original command with `--continue-show ID` in place of `--show ID` on the device that took control. This releases a disconnected pause without opening another window.

### Keep fine colored text sharp

In Linux **Receive**, select **Text clarity** before opening a Windows VM desktop (fleet or SSH) or a Windows app through a fleet host. It applies to the next viewer. For example:

```sh
python3 host/receiver.py --fleet machine.tailnet.ts.net desk --target windows --text-clarity
```

Most video shares one color sample across four pixels (4:2:0). **Text clarity** gives each pixel its own color sample (4:4:4). Look for **Text clarity (4:4:4)** in the viewer title to confirm it’s active. If a component doesn’t offer it, the viewer can still open with ordinary 4:2:0 video. It can’t restore detail already lost inside a remote app.

After a large redraw on a fast link, text can sharpen once more when the screen has been still for about a third of a second. New changes take priority. The viewer doesn’t need to reconnect or keep receiving frames while you read.

This mode uses software H.264 on the host and costs more CPU. Choose it for code and small colored type, or choose **Low bandwidth** for a constrained link. You can’t select both. Direct SSH app windows, KVMs and non-Windows sessions don’t offer this setting. See [host setup](#set-up-a-desktop-host) for the required updates.

### Work over a phone hotspot

On Linux, select **Low bandwidth** in **Receive** before opening a Windows VM desktop (fleet or SSH) or a Windows app through a fleet host. Screenferry keeps the original pixel dimensions, prefers hardware HEVC and limits video to 15 fps and 4 Mb/s instead of 40 Mb/s. The same limits apply to H.264 fallback. Direct SSH app windows don’t use this mode.

This is a video encoder budget, not a cap on your data plan. Keyframes can burst, and audio and camera traffic are separate. With a compatible VM bridge and a fleet viewer that reports frame delivery, each desktop screen can also lower its bitrate when frames arrive late and raise it again when the link clears.

### Type a password from a local provider

In a mapped Windows fleet app on Linux, take keyboard control and focus the password field. Click **Password** or press **Ctrl+Alt+P** once. Approve the provider if asked. Screenferry types automatically when the viewer has focus and you release the shortcut. **Cancel** or **Esc** stops a pending request.

Screenferry cannot verify which field is active inside another remote desktop. Use this only with a trusted guest and a visible password prompt. After the provider responds, the viewer waits up to three seconds for focus and key release. Losing control cancels the request. Losing focus during typing stops it. The viewer uses the same 30 ms gap, US keyboard and 256-character printable ASCII limit as **Type clipboard**, without using either clipboard or pressing Enter.

Set up local files in `~/.config/screenferry/` (or `$XDG_CONFIG_HOME/screenferry/`), owned by you with mode `0600`. Never put passwords in these files. Reopen the viewer after changing a mapping.

- `passwords.json` selects one provider and profile for each exact fleet host, workspace and Windows process name (without `.exe`). Multiple processes can share a profile. Titles are never matched.

  ```json
  {"targets":[{"host":"desk.example.ts.net","workspace":"desk","app":"ExampleClient","provider":"1password","profile":"Work"}]}
  ```

- For **1Password**, run `host/build-receiver` and `host/build-onepassword` (Go 1.27+ and cgo). In the desktop app, open **Settings → Developer**. Under **Developer Integrations**, enable **Integrate with 1Password SDKs**. The CLI and MCP switches are separate and aren't required. In `1password.json`, use the account name from the sidebar and the 26-character IDs of both the vault and the item. Prefer the vault ID over a name: two vaults in one account can have the same name. The helper requests the `password` field only. [Desktop approval](https://developer.1password.com/docs/sdks/desktop-app-integrations/) grants the helper process account-level access, not just that field. It exits after one request.

  ```json
  {"account":"Example Family","profiles":{"Work":{"vault":"zyxwvutsrqponmlkjihgfedcba","item":"abcdefghijklmnopqrstuvwxyz"}}}
  ```

To use another password manager, install a trusted `screenferry-password-NAME` executable beside `screenferry-view` and set `provider` to `NAME` (lowercase ASCII letters, digits and hyphens, starting with a letter or digit, up to 32 characters). The sole argument is a local profile label. Read your own private settings, authorize locally, and send one Unix `SOCK_SEQPACKET` message on fd 3: `P` followed by the password bytes, or a single `C` (configuration), `A` (access denied/unavailable), `L` (lookup failed) or `U` (unsupported). No newline. Exit on peer closure; the viewer allows 60 seconds. Never send credentials via logs, arguments, environment or clipboard. WebAuthn passkeys sign challenges and cannot be entered as password text.

### Control a Windows desktop

The Windows desktop viewer shows the enabled inputs on a movable strip. **Pause input** releases held keys and buttons without disconnecting or giving another device control. **Resume input** restores only the inputs you selected. **Fullscreen** also works with **F11**. Move or unpin the strip just as you would for an app window.

Click **Fit Desktop** in a window or in fullscreen to change the **Windows display resolution** once. On a compatible VirtIO display, Screenferry requests the viewer’s physical pixel size, excluding the pinned strip and rounding down to even pixels. If Windows doesn’t offer that size, Screenferry chooses a supported mode and the strip shows the actual size alongside the request. This can shrink the desktop and reflow open apps for everyone using the VM. Resizing the viewer alone never changes the display.

Fit Desktop requires mouse control, a single active Windows display, the updated signed-in Windows broker and a Clipferry guest mapping for that VM. Clipboard sharing can stay off.

**Type clipboard** types up to 256 printable US ASCII characters into the focused field without pressing Enter. **Send clipboard** instead sends one item to a mapped Windows guest. Both require keyboard input. On a fleet desktop, **Mediaferry** opens the device picker without starting a new share. Fit Window, Auto Fit, Oversize and Take control are app-window actions.

### Receive a full desktop over SSH

For a direct SSH connection, use an alias or `user@host` that already works without a prompt. Verify the host key in your terminal first.

- **Linux desktop:** Choose **Find displays**, pick an existing Hyprland display, then **Connect**. Run the Linux host setup below on the remote computer as the desktop user. For a local input method, use `python3 host/receiver.py HOST OUTPUT --desktop --native-text` with an updated host and viewer. This sends committed text without using the clipboard. Ordinary connections send physical keys for the remote layout.
- **Windows VM:** Enter the SSH host running the VM and its libvirt domain name. Select **Keyboard** and **Mouse** to control Windows, or leave both off to watch. Choose **Connect**. Input goes to Windows only while the viewer has focus. The terminal shortcut still shares both inputs. No hypervisor is needed on the laptop.
- **macOS desktop:** Connect to the signed-in Mac user, choose **Find displays**, then **Connect**. For Tart, use the guest’s SSH address, not the physical Mac’s. Only the selected guest display is shared.

Click the viewer to control it. **F11** toggles full screen. Minimize it to pause video without stopping the guest. On Wayland, moving to another workspace also pauses video when the compositor stops displaying the window. On return, the viewer stays blank with **Resuming…** in the title until a fresh picture arrives. Other screens and audio keep running.

For a receiver-only laptop, use GTK 3, PyGObject and OpenSSH. Run `host/build-receiver` with SDL2, PangoCairo and FFmpeg development libraries. Include the Wayland client development library for automatic workspace pausing and libepoxy for sharper app enlargement on OpenGL 3 or OpenGL ES 3. Other renderers use linear scaling. Launch `host/control` from the checkout.

### Reach a physical computer with KVMferry

Use a physical computer even when its operating system can’t run a remote desktop service. Connect its HDMI output and a USB data port to a **NanoKVM** or **NanoKVM Go**. KVMferry runs on the appliance. It sends the computer’s video to your Linux viewer and sends keystrokes and mouse movements back as USB input.

After setup, open **Screenferry → Receive → Session → Physical computers** on Linux. Select the **NanoKVM’s** Tailscale name, not the attached computer’s, then choose **Connect**. Keyboard and mouse start on when USB is ready. Uncheck either to disable it, or both to just watch.

<details>
<summary>Install KVMferry on a stock NanoKVM or NanoKVM Go</summary>

Both models need Tailscale SSH as root and **H.264 Direct**. Close other video modes first: the appliance has one active encoder mode, shared with the web interface.

On the Linux receiver install Rust via rustup and run `host/build-receiver`. Build for your board:

| Stock firmware | Rust target (`rustup target add TARGET`) | Build command |
| --- | --- | --- |
| Original NanoKVM (LicheeRV Nano, 2.5.4, local HTTP port 80) | `riscv64gc-unknown-linux-musl` | `host/build-kvmferry original` |
| NanoKVM Go (local HTTPS port 443, requires Clang and LLVM to build) | `armv7-unknown-linux-musleabihf` | `host/build-kvmferry go` |

The installer selects the matching binary. The original uses HTTP only on the device's loopback interface; the Go verifies its local certificate. Both carry the login and video between machines over Tailscale SSH.

```sh
host/install-kvmferry NODE
host/kvm-login NODE
tailscale ssh root@NODE /usr/local/bin/kvmferry status
python3 host/receiver.py --kvm NODE
```

`host/kvm-login` uses the existing NanoKVM web login. For a 1Password Login, use `op item get ITEM --format=json --reveal | host/kvm-login NODE --op-stdin` instead. It saves only a root-readable vendor session on the device. Repeat when the session expires or is revoked. A two-factor login challenge is not supported. No new Screenferry enrollment, network listener, firmware flash or change to the vendor services is needed.

`--kvm` defaults to keyboard and mouse when USB is configured, otherwise video only. Use `--view-only` to disable input or `--keyboard` or `--mouse` to request just one. Select absolute mouse mode on the NanoKVM. On the original, `status` reports encoder settings, not HDMI signal detection. To check the first picture without opening a viewer, run `tailscale ssh root@NODE /usr/local/bin/kvmferry probe`. Close the viewer to stop the on-demand host.

**Paste in a physical viewer:** focus a field on the attached computer, then press and release **Ctrl+Alt+V** to type the local clipboard through the shared keyboard. **Ctrl+V** and **Cmd+V** still paste from the attached computer’s clipboard. Use a US keyboard layout with Caps Lock off. The viewer rejects the whole item if it exceeds 256 characters or contains anything outside printable ASCII, including tabs and line breaks. Press Esc or switch focus to stop typing.

**Clipferry** works without a viewer. Select the NanoKVM and choose **Clipferry…**, or run `clipferry --kvm NODE`. Stage up to 64 KiB of UTF-8 on the appliance for 60 seconds, then copy it once to a local clipboard. Staging replaces the previous item. Anyone with root access to the appliance can retrieve it. To type into the attached computer, focus a field there and confirm typing here. This sends at most 256 printable US ASCII characters, never Enter or Tab. USB keyboard reports cannot read or set the attached computer’s OS clipboard.

**USB media is opt-in.** First build the board's binary above. On the Go, also run `host/build-kvm-go-uvc` on Linux. This builds a loadable camera module for the exact stock 4.19.125 kernel, not a firmware image. The installer rejects a different kernel image. Close viewers and disconnect the USB data cable before running `host/install-kvmferry NODE --media`. Reconnect USB and run `host/kvm-login NODE` again if the vendor session expired. To deliberately interrupt connected keyboard and mouse instead, append `--rebind`. On the Go, unlock the attached computer and approve the new accessory within five minutes using a different input device, or the installer restores stock USB.

Choose a role under **Receive → Physical computers**, or choose **Physical computer** in Mediaferry. Select local devices, then **Start sharing**. The camera sends 640×480 MJPEG at up to 15 fps; each audio direction is 48 kHz mono. On macOS the Go appears as **UVC Camera**, **Capture Inactive** (mic) and **Playback Inactive** (output). Stop sharing to release local devices. An idle camera responder keeps USB connected and supplies black frames instead of replaying your last image.

Before uninstalling or downgrading, stop sharing and disconnect USB. On the Go run `/usr/local/bin/kvm-go-media disable` on the appliance. On the original remove `/etc/init.d/S99kvmferry` and reboot the appliance; its stock kernel may leave USB disconnected after a live camera unbind. An upgrade saves `/usr/local/bin/kvmferry.previous`. Restore that executable to roll back, or remove both binaries and `/var/lib/kvmferry/session` to uninstall. If installed, remove `/usr/local/bin/kvm-gadget`, `/usr/local/bin/kvm-go-media`, `/etc/systemd/system/kvmferry-usb.service` and `/usr/local/lib/kvmferry/usb_f_uvc.ko`.

</details>

### Set up a desktop host

<details>
<summary>Set up a macOS guest</summary>

Inside the guest (macOS 15 or later, Xcode command line tools), run `macos/build --install` as the desktop user. Open **Screenferry Host** in your Applications folder and allow **Screen & System Audio Recording** and **Accessibility** in System Settings. Keep the guest signed in and unlocked. Anyone who can SSH as that user can control its desktop, so use a dedicated account.

Screenferry uses ScreenCaptureKit and VideoToolbox over SSH, not VNC. No changes to Tart or the physical Mac are needed. For a paired iPad, use the display name from **Find displays** in the fleet configuration below.

</details>

<details>
<summary>Set up a QEMU host</summary>

Use the SSH account that owns the running VM in `qemu:///session`. The guest needs a VirtIO graphics adapter, a USB keyboard (`<input type='keyboard' bus='usb'/>`) and preferably an absolute USB tablet. Don’t rely on the default PS/2 keyboard: it shares a controller with the PS/2 mouse, and one unread mouse byte stops all typing. Configure its display as `<graphics type='dbus' p2p='yes'/>` in the libvirt domain XML. Changing graphics on an existing VM requires a cold start; keep a recovery console available until you’ve tested it.

**Ultrawide desktops:** The Linux fleet viewer supports starting at 5120×1080 or 5120×1440 and switching resolutions while connected. Update both the viewer and the fleet host before switching. The VM stream accepts even dimensions up to 5120 pixels wide and 2304 high, within a 4096×2304 pixel budget. Above 4096 pixels wide, the sender uses software H.264 instead of GPU offload.

**Ultrawide Windows apps:** Update the Linux viewer, fleet host and window filter **before** the Windows broker and relay. Older components may reject wide frames or ignore wide Fit requests. With Text clarity or the raw NV12 path, 5120×1600 fits the same budget, including codec padding; 5120×2160 scales down. Above 4096 pixels wide the filter uses software H.264. The built-in Windows H.264 encoder stays limited to 4096 pixels wide.

**Two screens for one Windows session:** Give Windows two single-head VirtIO adapters named `ua-screenferry` and `ua-screenferry-aux`. Install the signed display drivers and choose **Extend these displays** in Windows. Pick one setup in the fleet host’s `[windows]` section:

- **SSH laptop and one fleet screen:** use `head = 1`. The laptop takes the first screen over SSH. The fleet screen takes the second.
- **Two fleet screens:** use `heads = [0, 1]` instead. The first device takes the first free screen in that order. Reverse the list to use the secondary first. A third device must wait for someone to disconnect, then try again. An existing viewer never moves to make room.

**Watch the primary without taking it over:** If the listener runs locally as the VM owner, build the VM tools there and set `local_primary_mirror = ["0123456789abcdef"]` in `[windows]`, replacing the example with the tablet’s **Screen ID** from **Display controls**. In **View only**, that tablet sees the primary, including Windows sign-in, even when another viewer owns it. Mirrors cannot receive keyboard or pointer input. Other tablets and connections with input still use `head` or `heads`; the secondary may be blank until Windows signs in. Mirroring is off by default.

The host needs QEMU’s D-Bus display module, Python libvirt bindings, a C++17 compiler, pkg-config and development libraries for GIO, libdrm, pixman, libswscale, libavutil and x264. From the checkout:

```sh
host/build-vm
mkdir -p ~/.local/bin
ln -s "$PWD/host/serve-vm" ~/.local/bin/screenferry-serve-vm
```

The bridge attaches to an existing guest. It doesn’t start a VM, open a network display port or change the audio device.

**Optional shared hardware encoder (Linux VM host).** If another workload needs the GPU, pass just its DRM **render node** to a dedicated unprivileged container. Run `host/build-vm va-worker` with FFmpeg `libavcodec` and `libavutil` development packages. Install `build/screenferry-va-worker` in the container with a VA-API driver supporting H.264 VBR and optionally HEVC Main. Run one non-root process per connection with its connected socket on stdin and stdout (systemd `Accept=yes`, `StandardInput=socket`, `StandardOutput=socket`), passing the chosen `/dev/dri/renderD…` as its only argument.

Use a private, two-endpoint virtual link with no physical ports, gateway or forwarding. **Never expose the worker to a LAN or tailnet:** the link carries unencrypted pixels and trusts its peer. Bind the listener to that private interface and restrict clients to the Screenferry service account. Export `SCREENFERRY_ENCODER=sfenc0:10.254.112.2:48261` (interface, numeric IPv4, port) in the VM launcher's environment. If the worker fails, the stream switches to software H.264; reconnect to retry hardware.

For Windows app sharing, update the signed-in broker and SSH relay together, install Brotli development headers and run `host/build-vm window-filter`. Set the same endpoint plus `SCREENFERRY_NV12_GUEST=win-vdi-guest` in the fleet service, using the exact **local** guest SSH alias. Only that alias sends lossless pixel changes over guest SSH. Direct SSH viewers and other guests keep their existing encoders. Remove the variables and restart the service to revert.

**Automatic H.265 (HEVC).** Build the Linux viewer with `host/build-receiver` and libva development headers. `build/screenferry-view --probe-hevc` succeeds when the viewer can offer hardware HEVC decoding. Updated fleet hosts and Linux viewers negotiate HEVC for Windows apps and desktops. Set `SCREENFERRY_HEVC_VM` in the fleet service to the exact updated hypervisor SSH alias for desktop sharing. A restricted SSH dispatcher must allow the existing VM command with a trailing `--hevc` and, for direct VM viewers, `.local/bin/screenferry-serve-vm --codecs`. Reconnect after updating both ends. Older viewers, incompatible hardware and direct SSH app windows use H.264. Set `SCREENFERRY_HEVC=off` on the viewer to force H.264.

**[Text clarity](#keep-fine-colored-text-sharp).** Rebuild the Linux viewer (`host/build-receiver`) and update the fleet listener if used. `build/screenferry-view --probe-text-clarity` checks decoder support without opening a display. The sender needs an 8-bit 4:4:4-capable x264 build, not a hardware encoder.

- **VM:** Update `host/serve-vm` and run `host/build-vm` on the hypervisor. Rebuild `host/build-vm mirror-0` if you use the optional mirror. A restricted SSH dispatcher must allow `.local/bin/screenferry-serve-vm --codecs --text-clarity` (expect `AVC AVC444`) and the existing authorized domain and head with `--text-clarity` appended.
- **Fleet app:** Update the Windows broker and SSH relay together. `screenferry-accessibility.exe --window-codecs` should print `BGRA`. Rebuild `host/build-vm window-filter` on the fleet host and set `SCREENFERRY_NV12_GUEST` to the exact **local** guest SSH alias as above. This alias permits the original pixel changes to cross the guest link. It needs more local bandwidth than NV12. `build/screenferry-window-filter --probe-text-clarity` should print `AVC444`.
  Windows app capture wakes on a new frame. For small edits, an updated gateway, filter and Windows broker can send just the changed rectangles. Both `screenferry-accessibility.exe --window-region-codecs` and `build/screenferry-window-filter --probe-window-regions` should print `REGIONS`. Older pairs keep the full-frame BGRA delta format.

For [Low bandwidth](#work-over-a-phone-hotspot) on direct VM connections, allow `--codecs --low-bandwidth` and the VM command with a final `--low-bandwidth` (with or without `--hevc`) in the SSH dispatcher.

The host sends video in paced chunks so input can get through during a large frame, and keeps only the newest pending desktop update. If a viewer stops answering a sent video probe for eight seconds, the host releases its screen and held input. Reconnect to claim a free screen. An idle desktop with a responsive viewer stays connected.

**Paste from Linux:** Install the Windows broker below and set up a key-only SSH alias for the signed-in Windows user. In `~/.config/screenferry/clipboard.toml`, map the exact hypervisor SSH name and VM domain to that guest alias:

```toml
["my-hypervisor"]
"win-vdi" = "my-windows-guest"
```

Update the receiver and the signed-in Windows broker together. On the first frame and each return from a paused connection, the viewer checks the mapped guest separately from video. Its title shows whether **Ctrl+Shift+V** can paste Linux text. A locked desktop, busy clipboard, missing route or outdated broker does not prevent viewing. Even a screen saver without a password can temporarily block paste. Return to the Windows desktop and press **Ctrl+Shift+V** to recheck. Once ready, press it again to paste. To check the route without reading or changing either clipboard, run `python3 host/receiver.py my-hypervisor win-vdi --check-clipboard`.

**Ctrl+V** stays native to Windows by default so in-VM copy/paste (including images and rich formatting) always works. **Ctrl+Shift+V** sends Linux text to Windows (or keeps Shift in **browser terminals / Claude** mode, or use **Ctrl+Alt+V** to keep both `Ctrl+V` and `Ctrl+Shift+V` 100% native), and **Ctrl+C** / **Ctrl+Shift+C** / **Ctrl+X** in the focused viewer pull copied Windows text back to Linux. If you prefer the Remmina workflow, choose **Ctrl+V pastes from this computer** in Receive (**Ctrl+Shift+V** then stays in Windows). Nothing is copied automatically on focus or reconnect. This choice lasts for one connection; a view-only session does not inherit it.

If the open viewer says **Linux paste off**, use **Clipferry → Send to Windows → Send clipboard text once** (or **Receive from Windows**) without closing it. Then press **Ctrl+V** in Windows.

</details>

## Private fleet workspaces

Use an iPad and an Android tablet as two different screens for one Linux session. Choose the iPhone microphone and speaker separately. Disconnecting a screen leaves the call running. Losing the phone cuts its audio rather than switching to another device. **Windows is a separate choice**: viewing Linux never starts a VM.

Replacing a disconnected screen? On Android or Linux, choose **Resume a disconnected workspace** before opening the Linux display (Linux CLI: `--fleet --resume`). On a Screenferry-managed seat, an empty replacement can take over the apps of one disconnected flat screen. If there are several candidates, or your new display already has work on it, nothing moves. The apps stay on the same computer. This choice lasts one connection and doesn’t enable input or media.

To try the Windows desktop example above, use the same full MagicDNS host (such as `machine.tailnet.ts.net`) and workspace ID on each device. Choose **Windows** on each. Start with a running VM and a [configured fleet host](#set-up-a-fleet-workspace).

1. **iPad:** Open **Private displays → Connect via Tailscale**. Leave input unchecked and connect to a regular Windows display. A watch-only mirror can’t accept input from another device.
2. **Android:** On the Surface Duo or another Android device, choose **Control another screen → Use as touchpad** and select the iPad’s screen. You can use a connected hardware keyboard instead.
3. **iPhone:** Open **Media → Connect via Tailscale → Check audio**. Select the available microphone, speaker or front camera and join. Leave Screenferry in the foreground. The VM needs a configured route for each device. If you run a second remote desktop inside Windows, that app controls whether the devices reach the inner session.

On Linux, use **Receive**. On Android, choose **Connect over Tailscale** for a display or **Share media** for a call. If Android replaces the Tailscale tunnel during a Windows **view-only** session, Screenferry tries once to reopen that display while the app is in focus. Choose **Cancel** to stop. Sessions with keyboard or pointer access require a manual reconnect.

Choose **Media** on iPhone or **Share media** on Android without adding a display. The picker checks the selected workspace before asking for device access. Linux offers configured, unclaimed roles. If the private PipeWire graph is offline, audio and PipeWire cameras disappear. An independent loopback camera can still be available. Missing camera output or required BlurCam files hide the camera. Check again after restoring them. The host verifies the device and starts processing only when you join. Windows offers the available audio directions wired to that guest and a camera only if the host has configured one. All choices start off. Opening a link or checking availability doesn’t start Windows or join a call. Leaving Screenferry stops sharing.

Checking doesn’t reserve a device. If another phone takes the microphone first, check again and choose another role. If the listener doesn’t support availability checks, update it before using these pickers.

### Set up a fleet workspace

<details>
<summary>Configure the Linux listener and workspace</summary>

Use a dedicated Linux account, not the laptop's desktop. The host needs Python 3.11+, the Linux build below, kernel Tailscale with `tailscale0`, and HTTPS certificates enabled on the tailnet. Allow the service account to request its own certificate through `tailscaled` (`TS_PERMIT_CERT_UID`). **Every tailnet device that can reach the listener can request the configured roles.** Screenferry checks membership with the local daemon, including during a connection. An IP address alone is not enough.

Example `/etc/screenferry/ambient.toml` (replace the address with the result of `tailscale ip -4`):

```toml
workspace = "desk"
address = "100.100.100.100"
admission = "tailnet"
aquamarine = true
```

For a dedicated Arch guest, run `host/build-fleet-headless` and `host/build-aquamarine` in addition to building the sender. The [system units](host/systemd/) assume `/opt/screenferry`, user `screenferry` (UID 1000), render access, Hyprland, `foot` and PipeWire. Install the three `.service` files under `/etc/systemd/system/`, then run `systemctl daemon-reload` and `systemctl enable --now screenferry-seat.service`. The seat starts the desktop and writes the `[linux]` pin for this login. Restart **only** `screenferry-listener.service` to reconnect clients without closing applications. Restarting the seat ends the desktop.

If you run your own seatless login instead, supply its `[linux]` pin manually. Start `python3 host/fleet_pipewire.py desk` for media, then `python3 host/fleet_config.py --config desk.toml serve` in another terminal. Load the matching Aquamarine plugin in that compositor for scoped input.

Optional settings:

| Section | Settings |
| --- | --- |
| `linux` | `session_id` (string), `signature`, `pid`, `start_ticks` (field 22 of the compositor’s `/proc/PID/stat`). Use the current seatless login and launch record. |
| `windows` | `host` (trusted SSH alias), `domain` (running guest), optional `head` (defaults to 0) or ordered `heads` pair. See QEMU setup above. |
| `macos` | `host` (guest SSH alias), `display` (the `Mac-…` name from **Find displays**). |
| `camera` | Set `width`, `height` and either `pipewire = true` for the private graph or `path` and `rdev` (decimal device number) for a dedicated NV12 loopback. Optional `fps` defaults to 30 for PipeWire and 15 for loopback. Set `blurcam` to the absolute path of the recipe’s `blurcam-nv12.py` with `--screenferry-nv12` support, its model and environment installed. |
| `recording` | `root` (private directory, mode 0700). Requires Call Memory on the service’s Python path. |

Install PyAV with H.264 support in the **listener’s Python environment**, not just the BlurCam environment. Run `python -I -B host/fleet_camera.py --check-decoder` there without opening a camera; append `hevc` to check optional HEVC support. A missing H.264 decoder hides the camera role. A missing required BlurCam installation blocks sharing. Leave `trust_sender_blur` off unless you trust **every authorized sender** to report filtering honestly. Setting it to `true` lets a Linux sender using its verified, registered BlurCam skip the host’s second blur pass. Raw cameras and mobile senders still use the configured host filter.

On a Linux receiver, check connectivity before opening a screen. The viewer is read-only unless you add `--keyboard` or `--mouse`. Use `--target windows` for an explicitly configured VM.

```sh
python3 host/fleet_client.py machine.tailnet.ts.net desk status
python3 host/fleet_client.py machine.tailnet.ts.net desk probe
python3 host/receiver.py --fleet machine.tailnet.ts.net desk
```

`status` checks the named Linux or Windows listener, lists available media roles and counts screens accepting each input. It doesn't claim a display, wake Windows or open devices. `[]` or `0` means none available. `null` means the check failed (exit 2). See `checkErrors` for each failed role: `denied` means the host explicitly declined the check, including requests it doesn't support; `no_reply` means it closed without answering; `invalid_reply` means it returned unexpected data. A refusal alone doesn't tell you which permission or host version is responsible. A failed identity check exits 1. These are separate snapshots, not reservations. `probe` tests the display connection itself; `READY` doesn't mean media is available.

If discovery returns no suggestions or reports an error, enter the MagicDNS host and workspace ID directly. A failed lookup doesn’t mean the workspace is offline.

Open the keyboard picker directly with `python3 host/fleet_client.py machine.tailnet.ts.net desk keyboard` (or add `--target windows` before `keyboard`). If a screen reconnects, select it again.

On iPhone, open **Connect via Tailscale**, enter the computer and workspace, choose Linux or Windows, then tap **Control a screen**. You can also open it from your call without hanging up. Choose **Use as touchpad** or **Use a keyboard** (a hardware keyboard must be connected), then tap a screen ID. Slide to move, tap to click, hold to drag or use two fingers to scroll or right-click. **Stop** releases input without leaving the call. Switching apps stops both. To reconnect, select the screen again.

On an Android phone or tablet, choose **Control another screen**. Enter the computer and workspace, then pick Linux or Windows. Choose **Use as touchpad** or a connected hardware keyboard, then select a screen to start. To check an Android display’s screen ID, press Back on that display. Slide one finger to move, tap to click, hold to drag, or use two fingers to scroll or right-click. During a call, you can still mute or stop media from the control panel. **Stop control** leaves media running. Switching apps stops control and media without disconnecting the remote display.

To use a dedicated mouse or trackpad from a Linux computer, run `python3 host/fleet_client.py machine.tailnet.ts.net desk pointer --role mouse --device /dev/input/eventN --display DISPLAY_DEVICE_ID`. Use `--role trackpad` for an indirect touchpad. On the display device, use `id` instead of `pointer …` to get its ID, or use `--display self` when the display is on the same computer. Only the named input device is captured, exclusively.

For Linux and Windows, update the sender and host together. Unplugging the pointer or disconnecting the selected display ends input. If the sender sleeps or falls more than 250 ms behind, it ends the pointer session rather than replaying old clicks. Reconnect explicitly to resume.

For an existing private LAN without Tailscale, keep `admission = "profile"` and a private LAN address. Run `python3 host/fleet_config.py --config desk.toml enroll --out ipad.json display keyboard trackpad`, then import the secret file privately and delete the transfer copy. Use separate profiles per device, `list` to review and `revoke DEVICE_ID` to revoke. A legacy ADB host uses `[android]` to map each 16-character device ID to an authorized serial. Don't enroll profiles for a tailnet listener.

</details>

<details>
<summary>Use a different device for the call</summary>

Select sound and camera independently of the screens. On a Linux endpoint use the exact `node.name` values from `pw-dump -r GRAPH`. Omit any role you don't want. An occupied or missing device stops the selection rather than switching to a default.

On updated Linux senders and fleet hosts, **Start sharing** grants the selected devices. Mediaferry opens the microphone and speaker independently as applications use them, then returns them to standby. Linux hosts check active application links; Windows guests with the signed-in application broker check active audio sessions. Unsupported routes can keep devices open while shared. **Stop sharing** ends the grant.

For a dedicated Windows loopback camera with `demand = true`, starting the VM or opening the picker isn't enough to start capture. QEMU must be streaming from the selected camera. Where Windows reports current camera use, that must be active too. Standby drops queued images, blanks the output and releases the sender camera without changing the selection.

For a Linux camera sender, install PyGObject with GStreamer (GstApp, GstVideo, PipeWire, video converters and parsers) for `/usr/bin/python3`, plus FFmpeg libraries with `libx264` and `libx265`. One process captures and encodes, using V4L2 hardware such as Apple AVE when available. Older hosts receive H.264. After a stall the sender requests a fresh keyframe rather than replaying the backlog.

Android and Apple (iOS/iPadOS) media clients negotiate the same host-native camera resolution/frame rate (`cam=WxH@FPS`), demand-driven camera standby (`DEMAND`), HEVC/H.264, and Opus VoIP audio (with PCM fallback) as Linux. Mobile senders discard pictures that are already 250 ms old. If a compressed picture is lost, the sender waits for a fresh keyframe instead of replaying old video or sending frames that depend on the missing picture.

After a brief connection stall, phone speakers skip late audio and resume with current speech instead of playing the backlog.

```sh
python3 host/fleet_endpoint.py machine.tailnet.ts.net desk --remote GRAPH \
    --mic SOURCE --speaker SINK --camera VIDEO_SOURCE
```

**Voice Boost in Mediaferry** makes quiet remote participants louder on your speakers or headphones. Select **Audio output** from Windows or Linux, then turn it on before sharing or while listening. No microphone is needed. If another Mediaferry window owns the live audio output, reopen that window. The effect runs on this computer after decoding and resets when sharing ends. It never changes your outgoing microphone, restarts devices, records audio or starts captions. The listening computer needs the Call Memory Python package and Linux Speex leveler (`leveler.so` with the mono S16LE interface). If unavailable, playback continues unchanged.

**Captions and notes:** In the Mediaferry device picker, **Call notes** opens a blank editor. You can type without sharing audio or starting transcription. **Save notes** creates a new private text file; save before quitting Mediaferry.

Start sharing audio, open **Live captions**, choose **Incoming audio**, **My microphone**, or both, then click **Start captions**. Mediaferry uses Call Memory’s configured transcription provider and fallbacks, not the tray’s translation mode. Check the displayed providers before starting: selected audio can go to a remote service. Mediaferry doesn’t archive audio or automatically save transcripts. **Stop captions**, closing the captions window, losing the share or reaching 30 minutes ends transcription. Reconnecting doesn’t resume it.

Use **Add captions** to copy the displayed text into your editable notes before closing the captions window. Requesting a draft sends the displayed captions, not your typed notes, to Call Memory’s configured notes provider and any enabled fallback. Manual notes work even when those providers are off. These options are independent of host-side call recording.

**Windows VMs with QEMU HD Audio:** Start the private graph with `python3 host/fleet_pipewire.py WORKSPACE --windows-hda` before starting the listener and VM. This feeds Windows in 10 ms blocks so its recording buffer doesn't lose parts of words. Network audio still uses 20 ms packets. Change an existing graph at the next planned VM shutdown, not during a call.

The host passes microphone samples through unchanged by default. To process the selected mic, set `SCREENFERRY_FLEET_MIC_PROCESSING` before starting the listener:

- `peak-limit` leaves about 3 dB of headroom for loud voices without adding delay. It cannot repair clipping at the microphone.
- `voice-boost` raises quiet speech using Call Memory’s local Speex leveler. It adds 5 ms of lookahead. Put the current Call Memory package on the listener’s Python path and install its current Linux noise filters under `CALL_MEMORY_ROOT`. If the leveler is missing or incompatible, the microphone stays unavailable. You can still use the speaker separately.

Neither option changes speaker volume or starts transcription. Muting or losing the microphone clears any buffered speech in the processor.

Start the meeting app **on the Linux workspace**, under its Wayland login. `host/fleet_meeting.py` waits for the selected devices and runs the app in a separate profile with only the workspace graph. It needs Bubblewrap, PipeWire with PulseAudio support, `pasta` and `ip`. For an audio-only call:

```sh
python3 host/fleet_meeting.py desk -- chromium
```

For the filtered PipeWire camera, install GStreamer’s PipeWire and base plugins, D-Bus, `xdg-desktop-portal` and its GTK backend. Run `host/build-fleet-grant` with the PipeWire development headers installed. Select the camera on the sending device, then explicitly share it with the sandboxed browser:

```sh
python3 host/fleet_meeting.py desk --pipewire-camera -- chromium --enable-features=WebRtcPipeWireCamera
```

The browser still asks each site for permission. If video stalls, the host sends black instead of leaving a face frozen on screen. A fresh picture can resume on the same connection before the camera lease expires. If the private graph or its camera portal restarts, reopen the meeting. Audio-only meetings don’t depend on the portal.

For Windows, use the Windows recipe’s `tools/fleet-windows` on the same host and dedicated account as the guest. Keep `fleet-windows-pipewire.conf` beside it in a private directory (mode `0700`). Group-writable installation directories are rejected. Before shutting down Windows, run the intended `start` command with `--check-only` and the selected `--audio speaker`, `--audio mic` or `--audio duplex` option. This checks the saved definition and private graph without changing the guest. Omit camera options: a read-only check cannot pin a camera.

Use a dedicated tailnet workspace with `[windows]` and no `[linux]`, `[macos]` or `[android]`. For audio, set `windows.audio_uuid` to the guest’s canonical UUID and use `bind-audio` after the approved cold start. For video, add `[camera]` with the `path`, `rdev`, `width` and `height` of the dedicated v4l2loopback device feeding QEMU’s `usb-video` camera. The camera works independently of `audio_uuid`. Without `[camera]`, Windows camera requests are denied. A display connection alone doesn’t route media. With neither route, Windows reports `media: []`.

Call Memory is off by default. With the meeting connected and permission to transcribe, preview the exact links using `python -m call_memory.live.fleet_routes desk status`. Use `allow TOKEN SECONDS` in place of `status` for a time-limited grant or `stop` to withdraw it. Reconnecting requires a fresh grant.

</details>

### Give an agent its own connection

On a Tailscale fleet, **membership is enough**. Any verified peer that can reach the listener can inspect controls, take screenshots and act as the signed-in user. Use Tailscale access rules to restrict who can reach it. There’s no Screenferry enrollment, profile or separate screenshot permission.

<details>
<summary>Connect an MCP client</summary>

Use this stdio command with the same full hostname, workspace and target as Receive:

```sh
uv run /path/to/screenferry/host/agent_mcp.py --host machine.tailnet.ts.net --workspace desk --target windows
```

Start with `list_windows`. Use `inspect_window` or `find` to locate native controls, `press` or `set_value` to operate them, and `wait_for` to verify the result. Native controls work without a viewer.

For “show me”, use `list_app_windows` and choose the exact **app** ID, not an accessibility ID or a title match. On ambiguity, ask. `show_me` checks that window and returns the receiver command. Run it only on the requested viewing device. A command isn't proof of a live view: check `control_status` for the window. While a person has control or the session is paused, stop acting. After handback, inspect the current window again; earlier screenshots and controls can be stale.

For text inside a canvas or nested remote desktop, install **Tesseract and English language data** on the machine running the MCP command (`tesseract --list-langs` should include `eng`). If inspection finds no usable controls or a native search misses, Screenferry reads the window locally. The response retains the native result and adds `ocr.lines` and `screenshot` metadata, **not the image**. Each line pairs its text with `[x, y, width, height, confidence]` for each word. If OCR is unavailable the result reports `ocr_error`; native tools and explicit screenshots still work.

- `read_text(window_id)` reads the visible text directly. To narrow the search, pass `region` such as `{"x":300,"y":30,"width":600,"height":200}`. Word positions are always relative to the full window’s top left.
- `click_text(window_id, screenshot_id, "Continue")` uses the latest OCR snapshot. It requires one confident, case-insensitive whole-word phrase on a single line. If labels repeat, read a smaller region first. Check the result before repeating an action.
- For icons or unclear layouts, `screenshot(window_id)` returns a PNG for the agent to inspect or pass to a vision model it chooses. Screenferry never calls a model. Use the same optional `region` to share only a crop. For `click(window_id, screenshot_id, x, y)`, add the crop’s `origin_x` and `origin_y` to its zero-based image coordinates. A new capture replaces the previous target; a click consumes it. Read again after any UI change or reconnect.

Connected receivers appear under `receivers`. Use their `window_id` to read the remote surface without local desktop chrome. With no native windows and just one receiver, `list_windows` automatically reads its text. With several receivers, choose one by ID. View-only receivers cannot send clicks.

For native controls, the fleet host uses its pinned Linux session, configured Mac host or Windows `[applications]` guest alias. If Windows has no app route, set `windows = "windows-guest"` under `[accessibility]` in the host configuration. This is the SSH destination **inside the guest**, not the hypervisor.

- **Linux:** use the pinned `[linux]` session above, with AT-SPI2 and Python GObject bindings. Window snapshots require `grim -T` and compositor support for single-window capture.
- **Mac:** use the Mac host above with Accessibility enabled. Only video and snapshots require Screen Recording. Snapshots require macOS to expose an exact window ID.
- **Windows:** in the signed-in desktop, run `.\windows\install.ps1 -AtSignIn` in non-elevated PowerShell with the .NET SDK, or add `-Package` with a self-contained Windows publish directory. This replaces the old Startup shortcut with a per-user **Screenferry Accessibility** task. It runs without a console, only while you're signed in. Every minute, Task Scheduler starts the broker if it's not already running. To stop guest access, **disable the task and then end it** in Task Scheduler. For a manual install, omit `-AtSignIn` on first install and run `screenferry-accessibility-broker --broker` on subsequent sign-ins. SSH still uses `screenferry-accessibility`.

On Linux, native window clicks invoke the accessible control under the pixel. For a canvas or a window with no accessible controls, use the receiver image instead. Existing private, non-Tailscale hosts still accept `--profile /private/agent.json` with the permissions stored on that host.

</details>

## Setup

### Ask an agent to install Screenferry

Give your coding agent the [installation skill](SKILL.md) and describe which devices should do what. For example:

> Read https://raw.githubusercontent.com/open-horizon-labs/screenferry/main/SKILL.md and set up this Linux laptop to view one Windows app. Check whether I can use the laptop’s microphone and camera in that VM, but don’t turn either on.

The skill covers installation, checks and troubleshooting. It doesn’t require giving the agent remote desktop control.

### Install manually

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

- **Linux:** Python, systemd user services, GTK, PyGObject, Ayatana AppIndicator, ADB and the [wf-recorder build dependencies](https://github.com/ammen99/wf-recorder). Enable Avahi for Wi-Fi discovery.
- **Sharing with a Linux laptop:** Install libxkbcommon on the host before building. The compositor must support Wayland virtual keyboard and virtual pointer input.
- **Android:** Set `ANDROID_JAR` to the `android.jar` from SDK platform 36 or newer and `BUILD_TOOLS` to the SDK build-tools directory. On ARM Linux, point `AAPT2` at a native `aapt2`.
- **Direct hardware capture:** Recent Wayland protocols, GBM, EGL, OpenGL ES, libdrm, libswscale, libavcodec and xxHash. `host/build` reports if direct capture is unavailable.

</details>

<details>
<summary>Enable Spatial Workspace on Vision Pro</summary>

Individual app windows require the Aquamarine plugin and direct Apple hardware encoding. The full desktop works without the plugin.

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
