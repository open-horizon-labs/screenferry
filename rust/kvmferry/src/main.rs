//! One process per Tailscale SSH attachment. Never open vin_video.sock: accepting
//! another reader there disconnects the stock NanoKVM server.
mod audio;
mod clipboard;
mod hid;
mod uvc;
mod vendor;

use hid::Hid;
use screenferry_core::video::Video;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::net::Shutdown;
use std::os::fd::{AsFd, AsRawFd};
use std::time::{Duration, Instant};
use std::{env, thread};
use tungstenite::Message;
use vendor::{CONTROL, ORIGINAL, Socket, VIDEO, Vendor, tcp};

fn unpack(bytes: &[u8]) -> io::Result<(u64, &[u8])> {
    if bytes.len() <= 9 || bytes[0] > 1 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid NanoKVM direct video envelope",
        ));
    }
    Ok((
        u64::from_le_bytes(bytes[1..9].try_into().unwrap()),
        &bytes[9..],
    ))
}

// A newly attached client may receive the previous session's status *before*
// the server switches to direct mode. Give it time to deliver an actual frame.
fn next_frame<W: Write>(socket: &mut Socket, video: &mut Video<W>) -> io::Result<()> {
    let mut status = None;
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(8) {
        match socket.read() {
            Ok(Message::Binary(data)) => {
                let (pts, payload) = unpack(&data)?;
                let forwarded = video.push(pts, payload)?;
                if ORIGINAL {
                    // Release a slot only after the writer consumes this frame.
                    // Pre-IDR parameter sets also occupy slots in the vendor queue.
                    socket.send(frame_ack(pts)).map_err(io::Error::other)?;
                }
                if forwarded {
                    return Ok(());
                }
            }
            Ok(Message::Text(data)) => {
                let event: serde_json::Value = serde_json::from_str(&data)?;
                if event["event"] == "video-status" {
                    status = event["data"].as_str().and_then(|s| s.parse::<i32>().ok());
                }
            }
            Ok(Message::Close(_)) => {
                return Err(io::Error::other("NanoKVM closed the video session"));
            }
            Ok(_) => (),
            Err(tungstenite::Error::Io(e))
                if matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                ) =>
            {
                break;
            }
            Err(e) => return Err(io::Error::other(e)),
        }
    }
    Err(io::Error::other(match status {
        Some(-4) => {
            "Another NanoKVM client changed video mode; select H.264 Direct or close that stream"
                .into()
        }
        Some(-5) => "NanoKVM video capture is disabled".into(),
        other => format!(
            "No H.264 picture from NanoKVM (status {other:?}); check the source and video cable"
        ),
    }))
}

fn frame_ack(pts: u64) -> Message {
    let mut ack = Vec::with_capacity(9);
    ack.push(2);
    ack.extend_from_slice(&pts.to_le_bytes());
    Message::binary(ack)
}

fn input(socket: &mut Socket, mask: u8) -> io::Result<()> {
    let mut keyboard_mouse = if ORIGINAL {
        Hid::legacy(mask)
    } else {
        Hid::new(mask)
    };
    let mut stdin = File::from(io::stdin().as_fd().try_clone_to_owned()?);
    let mut record = [0; 7];
    let mut offset = 0;
    let mut heartbeat = Instant::now();
    let send = |socket: &mut Socket, frame: &[u8]| {
        socket
            .send(Message::binary(frame.to_vec()))
            .map_err(io::Error::other)
    };
    let result = (|| loop {
        let mut events = [stdin.as_raw_fd(), tcp(socket).as_raw_fd()].map(|fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        });
        // SAFETY: both owned descriptors and the two-element array live through poll.
        if unsafe { libc::poll(events.as_mut_ptr(), events.len() as _, 1000) } < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e);
        }
        if events[1].revents != 0
            && matches!(socket.read().map_err(io::Error::other)?, Message::Close(_))
        {
            return Err(io::Error::other("NanoKVM closed input"));
        }
        if events[0].revents != 0 {
            let n = stdin.read(&mut record[offset..])?;
            if n == 0 {
                return Ok(());
            }
            offset += n;
            if offset == record.len() {
                keyboard_mouse.event(record, |frame| send(socket, frame))?;
                offset = 0;
            }
        }
        if heartbeat.elapsed() >= Duration::from_secs(10) {
            send(socket, &[0])?;
            heartbeat = Instant::now();
        }
    })();
    let release = keyboard_mouse.release(|frame| send(socket, frame));
    let _ = socket.close(None);
    result.and(release)
}

fn usb_state() -> io::Result<String> {
    let udc = fs::read_dir("/sys/class/udc")?
        .next()
        .ok_or_else(|| io::Error::other("no USB controller"))??;
    Ok(fs::read_to_string(udc.path().join("state"))?
        .trim()
        .to_owned())
}

fn video_status() -> io::Result<String> {
    let dir = if ORIGINAL {
        "/kvmapp/kvm"
    } else {
        "/proc/lt7911_info"
    };
    let read =
        |name: &str| fs::read_to_string(format!("{dir}/{name}")).map(|s| s.trim().to_owned());
    if ORIGINAL {
        // These are encoder statistics, not proof of a live HDMI signal.
        return Ok(format!(
            "encoder {} {}x{} at {} fps",
            read("type")?,
            read("width")?,
            read("height")?,
            read("now_fps")?
        ));
    }
    let signal = read("status")?;
    let power = read("power")?;
    if signal == "disappear" {
        return Ok(format!("no input signal (capture chip power: {power})"));
    }
    Ok(format!(
        "{signal}, {}x{} at {} fps (capture chip power: {power})",
        read("width")?,
        read("height")?,
        read("fps")?
    ))
}

fn serve(vendor: Vendor, mask: u8) -> io::Result<()> {
    let control = if mask == 0 {
        None
    } else {
        let state = usb_state()?;
        if state != "configured" {
            return Err(io::Error::other(format!(
                "USB is {state}, not configured; check the target or connect view-only"
            )));
        }
        Some(vendor.open(CONTROL)?)
    };
    let mut stream = vendor.open(VIDEO)?;
    // stdout's normal line buffering can hold the end of an idle desktop's IDR.
    let mut output = Video::new(File::from(io::stdout().as_fd().try_clone_to_owned()?));
    next_frame(&mut stream, &mut output)?;
    if let Some(mut socket) = control {
        let video = tcp(&stream).try_clone()?;
        thread::Builder::new().name("input".into()).spawn(move || {
            if let Err(e) = input(&mut socket, mask) {
                eprintln!("KVMferry input: {e}");
            }
            let _ = video.shutdown(Shutdown::Both);
        })?;
    }
    loop {
        next_frame(&mut stream, &mut output)?;
    }
}

fn run() -> io::Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    match args.as_slice() {
        [cmd] if cmd == "--version" => println!("kvmferry {}", env!("CARGO_PKG_VERSION")),
        [cmd, action] if cmd == "clipboard" => return clipboard::run(action),
        [cmd] if cmd == "camera-device" => return uvc::device(),
        [cmd] if cmd == "audio-probe" => {
            if usb_state()? != "not attached" {
                return Err(io::Error::other("unplug USB before the duplex bench test"));
            }
            audio::probe()?;
            println!("USB audio duplex: 48000 Hz mono S16_LE");
        }
        [role] if matches!(role.as_str(), "camera" | "mic" | "speaker") => {
            if usb_state()? != "configured" {
                return Err(io::Error::other("NanoKVM USB is not configured"));
            }
            if role == "camera" {
                return uvc::serve();
            }
            return audio::serve(role);
        }
        [cmd] if cmd == "status" => {
            println!("USB: {}", usb_state()?);
            println!("Video: {}", video_status()?);
            let mut control = Vendor::local()?.open(CONTROL)?;
            control.close(None).map_err(io::Error::other)?;
            println!("NanoKVM control: authenticated");
        }
        [cmd] if cmd == "probe" => {
            let mut socket = Vendor::local()?.open(VIDEO)?;
            let mut frame = Vec::new();
            next_frame(&mut socket, &mut Video::new(&mut frame))?;
            println!(
                "H.264: {}x{}, {} bytes",
                u16::from_be_bytes([frame[0], frame[1]]),
                u16::from_be_bytes([frame[2], frame[3]]),
                frame.len() - 24
            );
        }
        [cmd, mask] if cmd == "serve" && matches!(mask.as_str(), "0" | "1" | "2" | "3") => {
            return serve(Vendor::local()?, mask.as_bytes()[0] - b'0');
        }
        _ => {
            return Err(io::Error::other(
                "usage: kvmferry status | probe | serve MASK | clipboard put|get|type|type-staged | mic | speaker | camera",
            ));
        }
    }
    Ok(())
}

fn main() -> std::process::ExitCode {
    match run() {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(e) if e.kind() == io::ErrorKind::BrokenPipe => std::process::ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("KVMferry: {e}");
            std::process::ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn direct_frame_is_little_endian_and_payload_is_not_copied() {
        let frame = [1, 8, 7, 6, 5, 4, 3, 2, 1, 0, 0, 0, 1, 0x65];
        let (time, body) = unpack(&frame).unwrap();
        assert_eq!(time, 0x0102030405060708);
        assert_eq!(frame_ack(time).into_data()[..], [2, 8, 7, 6, 5, 4, 3, 2, 1]);
        assert_eq!(body.as_ptr(), frame[9..].as_ptr());
        for end in 0..=9 {
            assert!(unpack(&frame[..end]).is_err());
        }
        assert!(unpack(&[2; 10]).is_err());
    }
}
