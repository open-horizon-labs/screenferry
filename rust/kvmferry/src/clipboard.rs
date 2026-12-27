//! One-shot Clipferry transfers. This is the adapter's own slot, never the
//! attached computer's clipboard. Only explicit typing opens a control socket.

use crate::hid::Hid;
use crate::vendor::{CONTROL, ORIGINAL, Vendor};
use screenferry_core::input::KEYBOARD;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use std::time::Duration;
use std::{env, thread};
use tungstenite::Message;

// /run is root-owned tmpfs on both stock boards. Keep the inode stable for
// flock, truncating it on consumption or expiry so no old text remains.
const SLOT: &str = "/run/kvmferry.clip";
const TIMER: &str = "/run/kvmferry.clip.timer";
const LIMIT: usize = 64 * 1024;
const TYPE_LIMIT: usize = 256;
const TTL: u64 = 60;
const INVALID: &str = "expected nonempty UTF-8 text up to 64 KiB without NUL";
const EMPTY: &str = "no staged text or item expired";
const UNSUPPORTED: &str = "typing requires 1–256 printable US ASCII characters, no line breaks";

fn private_file(path: &str) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.uid() != 0 || meta.nlink() != 1 || meta.mode() & 0o777 != 0o600 {
        return Err(io::Error::other("unsafe clipboard file"));
    }
    Ok(file)
}

fn now() -> io::Result<u64> {
    // Boot-relative seconds, independent of wall clock setup or NTP jumps.
    fs::read_to_string("/proc/uptime")?
        .split('.')
        .next()
        .and_then(|s| s.parse().ok())
        .ok_or_else(|| io::Error::other("cannot check clipboard lifetime"))
}

fn read_text(mut source: impl Read, framed: bool) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    if framed {
        // Check the whole frame before sending even the first key. An SSH
        // disconnect mid-input must not turn a prefix into a valid request.
        let mut header = [0; 4];
        source.read_exact(&mut header)?;
        let size = u32::from_be_bytes(header) as usize;
        if !(1..=LIMIT).contains(&size) {
            return Err(io::Error::other(INVALID));
        }
        data.resize(size, 0);
        source.read_exact(&mut data)?;
        if source.read(&mut [0])? != 0 {
            return Err(io::Error::other(INVALID));
        }
    } else {
        source.take(LIMIT as u64 + 1).read_to_end(&mut data)?;
    }
    if data.is_empty() || data.len() > LIMIT || data.contains(&0) || str::from_utf8(&data).is_err()
    {
        return Err(io::Error::other(INVALID));
    }
    Ok(data)
}

fn write_frame(mut out: impl Write, data: &[u8]) -> io::Result<()> {
    out.write_all(&(data.len() as u32).to_be_bytes())?;
    out.write_all(data)
}

fn store(
    mut file: &File,
    data: &[u8],
    start_timer: impl FnOnce() -> io::Result<()>,
) -> io::Result<()> {
    let deadline = now()? + TTL;
    file.set_len(0)?;
    file.rewind()?;
    let result = file
        .write_all(&deadline.to_be_bytes())
        .and_then(|()| write_frame(file, data))
        .and_then(|()| start_timer());
    if result.is_err() {
        file.set_len(0)?;
    }
    result
}

fn remaining(mut file: &File, now: u64) -> io::Result<u64> {
    file.rewind()?;
    let mut bytes = [0; 8];
    if file.metadata()?.len() >= 8 {
        file.read_exact(&mut bytes)?;
    }
    let left = u64::from_be_bytes(bytes).saturating_sub(now);
    if !(1..=TTL).contains(&left) {
        file.set_len(0)?;
        return Ok(0);
    }
    Ok(left)
}

fn staged(file: &File) -> io::Result<Vec<u8>> {
    if remaining(file, now()?)? == 0 {
        return Err(io::Error::other(EMPTY));
    }
    read_text(file, true)
}

fn take(file: &File) -> io::Result<Vec<u8>> {
    let data = staged(file)?;
    file.set_len(0)?;
    Ok(data)
}

fn timer_available(timer: &File) -> io::Result<bool> {
    match timer.try_lock() {
        Ok(()) => Ok(true),
        Err(fs::TryLockError::WouldBlock) => Ok(false),
        Err(fs::TryLockError::Error(e)) => Err(e),
    }
}

fn start_timer() -> io::Result<()> {
    // The current timer rechecks the deadline under the slot lock before it
    // exits. Do not spawn new processes for replacements while it is running.
    if !timer_available(&private_file(TIMER)?)? {
        return Ok(());
    }
    // Detach from the SSH pipes. The timer can outlive the one-shot command.
    Command::new("/proc/self/exe")
        .args(["clipboard", "expire"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()?;
    Ok(())
}

fn expire() -> io::Result<()> {
    let slot = private_file(SLOT)?;
    slot.lock()?;
    let timer = private_file(TIMER)?;
    // Another put may have started a timer before this one got scheduled.
    if !timer_available(&timer)? {
        return Ok(());
    }
    loop {
        let left = remaining(&slot, now()?)?;
        if left == 0 {
            // Release the timer before allowing the next writer in.
            drop(timer);
            return Ok(());
        }
        slot.unlock()?;
        thread::sleep(Duration::from_secs(left));
        slot.lock()?;
    }
}

// US keyboard rows in Linux evdev order. Never map a control, including
// Return, Tab or Escape. The whole item is checked before opening a socket.
fn key(byte: u8) -> Option<(u8, bool)> {
    const ROWS: &[(u8, &[u8], &[u8])] = &[
        (2, b"1234567890-=", b"!@#$%^&*()_+"),
        (16, b"qwertyuiop[]", b"QWERTYUIOP{}"),
        (30, b"asdfghjkl;'`", b"ASDFGHJKL:\"~"),
        (43, b"\\zxcvbnm,./", b"|ZXCVBNM<>?"),
    ];
    if byte == b' ' {
        return Some((57, false));
    }
    for &(start, plain, shifted) in ROWS {
        for (row, shift) in [(plain, false), (shifted, true)] {
            if let Some(offset) = row.iter().position(|&b| b == byte) {
                return Some((start + offset as u8, shift));
            }
        }
    }
    None
}

fn validate_keys(data: &[u8]) -> io::Result<()> {
    if !(1..=TYPE_LIMIT).contains(&data.len()) || !data.iter().all(|&b| key(b).is_some()) {
        return Err(io::Error::other(UNSUPPORTED));
    }
    Ok(())
}

fn emit(hid: &mut Hid, byte: u8, mut send: impl FnMut(&[u8]) -> io::Result<()>) -> io::Result<()> {
    let (code, shift) = key(byte).ok_or_else(|| io::Error::other(UNSUPPORTED))?;
    if shift {
        hid.event([17, 0, 42, 0, 0, 0, 0], &mut send)?;
    }
    let press = hid.event([17, 0, code, 0, 0, 0, 0], &mut send);
    let release = hid.release(send);
    press.and(release)
}

fn configured() -> io::Result<()> {
    if crate::usb_state()? != "configured" {
        return Err(io::Error::other("USB keyboard not connected"));
    }
    Ok(())
}

fn type_text(data: &[u8], staged: Option<&File>) -> io::Result<()> {
    validate_keys(data)?;
    configured()?;
    let mut control = Vendor::local()?.open(CONTROL)?;
    let mut hid = if ORIGINAL {
        Hid::legacy(KEYBOARD)
    } else {
        Hid::new(KEYBOARD)
    };
    if let Some(file) = staged {
        // Authentication can take time. Do not replay even after partial input.
        if remaining(file, now()?)? == 0 {
            return Err(io::Error::other(EMPTY));
        }
        file.set_len(0)?;
    }
    for &byte in data {
        configured()?;
        emit(&mut hid, byte, |frame| {
            control
                .send(Message::binary(frame.to_vec()))
                .map_err(io::Error::other)?;
            thread::sleep(Duration::from_millis(8));
            Ok(())
        })?;
    }
    control.close(None).map_err(io::Error::other)
}

pub fn run(action: &str) -> io::Result<()> {
    if action == "expire" {
        return expire();
    }
    let framed = env::var_os("KVMFERRY_CLIP_FRAMED").is_some();
    let input = match action {
        "put" | "type" => read_text(io::stdin().lock(), framed)?,
        "get" | "type-staged" => Vec::new(),
        _ => {
            return Err(io::Error::other(
                "usage: kvmferry clipboard put|get|type|type-staged",
            ));
        }
    };
    // Never queue input behind another typist: focus could have changed.
    let file = private_file(SLOT)?;
    file.try_lock()
        .map_err(|_| io::Error::other("clipboard busy"))?;
    match action {
        "put" => store(&file, &input, start_timer)?,
        "get" => {
            let data = take(&file)?;
            return if framed {
                write_frame(io::stdout().lock(), &data)
            } else {
                io::stdout().write_all(&data)
            };
        }
        "type" => type_text(&input, None)?,
        "type-staged" => type_text(&staged(&file)?, Some(&file))?,
        _ => unreachable!(),
    }
    io::stdout().write_all(b"OK\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::FromRawFd;

    #[test]
    fn malformed_or_partial_frame_never_becomes_text() {
        for data in [b"".as_slice(), b"\0", b"\xff", &vec![b'x'; LIMIT + 1]] {
            assert!(read_text(data, false).is_err());
        }
        let mut frame = Vec::new();
        let data = "café\n".as_bytes();
        write_frame(&mut frame, data).unwrap();
        assert_eq!(read_text(frame.as_slice(), true).unwrap(), data);
        for n in 0..frame.len() {
            assert!(read_text(&frame[..n], true).is_err());
        }
        frame.push(b'x');
        assert!(read_text(frame.as_slice(), true).is_err());
    }

    #[test]
    fn expiry_and_timer_failure_erase_content() {
        // SAFETY: memfd_create returns a fresh, anonymous descriptor on success.
        let fd = unsafe { libc::memfd_create(c"clip-test".as_ptr(), libc::MFD_CLOEXEC) };
        assert!(fd >= 0);
        let file = unsafe { File::from_raw_fd(fd) };
        store(&file, b"new\nline", || Ok(())).unwrap();
        assert!(validate_keys(&staged(&file).unwrap()).is_err());
        assert_eq!(take(&file).unwrap(), b"new\nline");
        assert!(take(&file).is_err());
        store(&file, b"first", || Ok(())).unwrap();
        store(&file, b"two", || Ok(())).unwrap();
        assert_eq!(staged(&file).unwrap(), b"two");
        assert_eq!(remaining(&file, now().unwrap() + TTL).unwrap(), 0);
        assert!(staged(&file).is_err());
        assert!(store(&file, b"third", || Err(io::Error::other("timer"))).is_err());
        assert_eq!(file.metadata().unwrap().len(), 0);
    }

    #[test]
    fn only_printable_ascii_can_reach_the_keyboard() {
        for b in 0..=255 {
            assert_eq!(validate_keys(&[b'a', b]).is_ok(), (32..=126).contains(&b));
        }
        assert!(validate_keys(&[b'x'; TYPE_LIMIT + 1]).is_err());
        assert!(validate_keys(b"").is_err());
    }

    #[test]
    fn both_models_send_only_key_presses_and_release_after_each_character() {
        for (mut hid, offset) in [(Hid::legacy(KEYBOARD), 1), (Hid::new(KEYBOARD), 13)] {
            let mut reports = Vec::new();
            for &b in b"aA!? " {
                emit(&mut hid, b, |frame| {
                    reports.push((frame[offset], frame[offset + 2]));
                    Ok(())
                })
                .unwrap();
            }
            assert_eq!(
                reports,
                [
                    (0, 4),
                    (0, 0),
                    (2, 0),
                    (2, 4),
                    (0, 0),
                    (2, 0),
                    (2, 30),
                    (0, 0),
                    (2, 0),
                    (2, 56),
                    (0, 0),
                    (0, 44),
                    (0, 0),
                ]
            );
        }
    }

    #[test]
    fn failed_shifted_press_still_attempts_release() {
        let mut calls = 0;
        let result = emit(&mut Hid::legacy(KEYBOARD), b'X', |frame| {
            calls += 1;
            if calls == 2 {
                return Err(io::Error::other("disconnected"));
            }
            if calls == 3 {
                assert_eq!(&frame[1..], &[0; 8]);
            }
            Ok(())
        });
        assert!(result.is_err());
        assert_eq!(calls, 3);
    }
}
