//! UVC activation gates the whole composite: on open with stock 5.10, on
//! SETUP subscription with the Go driver. Keep one owner across SSH leases.
mod control;
mod video;

use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::time::{Duration, Instant};
use video::Video;

const SOCKET: &str = "/run/kvmferry-camera.sock";
const WIDTH: u32 = 640;
const HEIGHT: u32 = 480;
const INTERVAL: u32 = 666_666; // UVC units of 100 ns
const PERIOD: Duration = Duration::from_nanos(INTERVAL as u64 * 100);
const MAX_FRAME: usize = 512 * 1024;
const EXPIRY: Duration = Duration::from_millis(250);
const BLACK: &[u8] = include_bytes!("uvc/black.jpg");

fn ready() -> io::Result<()> {
    let mut output = io::stdout().lock();
    output.write_all(b"READY\n")?;
    output.flush()
}

fn watch(fd: RawFd, events: i16) -> libc::pollfd {
    libc::pollfd {
        fd,
        events,
        revents: 0,
    }
}

fn poll(fds: &mut [libc::pollfd], timeout: i32) -> io::Result<()> {
    // SAFETY: all descriptors remain open and the slice is writable during poll.
    while unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, timeout) } < 0 {
        let e = io::Error::last_os_error();
        if e.kind() != io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
    Ok(())
}

/// One SSH attachment. A busy or missing camera must fail before READY.
pub fn serve() -> io::Result<()> {
    let mut socket = UnixStream::connect(SOCKET)?;
    socket.set_read_timeout(Some(Duration::from_secs(2)))?;
    socket.set_write_timeout(Some(EXPIRY))?;
    let mut accepted = [0];
    socket.read_exact(&mut accepted)?;
    if accepted != [1] {
        return Err(io::Error::other("another camera sender is active"));
    }
    let mut input = File::from(io::stdin().as_fd().try_clone_to_owned()?);
    let mut fds = [
        watch(input.as_raw_fd(), libc::POLLIN),
        watch(socket.as_raw_fd(), libc::POLLIN),
    ];
    let mut buffer = [0; 32 * 1024];
    ready()?;
    loop {
        poll(&mut fds, -1)?;
        if fds[1].revents != 0 {
            return Err(io::Error::other("camera device ended the attachment"));
        }
        if fds[0].revents & libc::POLLHUP != 0 {
            // A closed SSH pipe can still be readable. Revoke instead of
            // replaying whatever was buffered when the sender left.
            return Ok(());
        }
        let n = input.read(&mut buffer)?;
        if n == 0 {
            return Ok(());
        }
        socket.write_all(&buffer[..n])?;
    }
}

// Skip complete JPEG marker segments, not arbitrary occurrences of SOF inside
// e.g. an APP thumbnail. Only the negotiated baseline MJPEG mode is accepted.
fn matches_mode(jpeg: &[u8]) -> bool {
    if !jpeg.starts_with(&[0xff, 0xd8]) || !jpeg.ends_with(&[0xff, 0xd9]) {
        return false;
    }
    let mut rest = &jpeg[2..];
    while let [0xff, marker, hi, lo, ..] = rest {
        let length = u16::from_be_bytes([*hi, *lo]) as usize;
        if length < 2 || rest.len() < length + 2 {
            return false;
        }
        match marker {
            0xc0 => {
                return length >= 8
                    && rest[4] == 8
                    && u16::from_be_bytes([rest[5], rest[6]]) as u32 == HEIGHT
                    && u16::from_be_bytes([rest[7], rest[8]]) as u32 == WIDTH;
            }
            0xda | 0xd9 => return false,
            _ => rest = &rest[2 + length..],
        }
    }
    false
}

struct Sender {
    socket: UnixStream,
    incoming: Vec<u8>,
    used: usize,
    end: usize,
    started: Option<Instant>,
    latest: Vec<u8>,
    picture: Option<(usize, Instant)>,
}

impl Sender {
    fn new(socket: UnixStream) -> Self {
        Self {
            socket,
            incoming: vec![0; MAX_FRAME + 4],
            used: 0,
            end: 4,
            started: None,
            latest: vec![0; MAX_FRAME + 4],
            picture: None,
        }
    }

    fn invalidate(&mut self) {
        // Preserve framing across a USB stop/start but never publish the rest
        // of a picture whose header came from the previous stream.
        self.started = None;
        self.picture = None;
    }

    // At most one nonblocking read per poll. Always drain the sender even if
    // USB is stopped or blocked; keep only the newest complete picture.
    fn receive(&mut self, live: bool, now: Instant) -> io::Result<bool> {
        let n = match self.socket.read(&mut self.incoming[self.used..self.end]) {
            Ok(0) => return Ok(false),
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(true),
            Err(e) => return Err(e),
        };
        if self.used == 0 {
            self.started = live.then_some(now);
        }
        self.used += n;
        if self.used == self.end {
            if self.end == 4 {
                let len = u32::from_be_bytes(self.incoming[..4].try_into().unwrap()) as usize;
                if !(1..=MAX_FRAME).contains(&len) {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "invalid JPEG size",
                    ));
                }
                self.end += len;
            } else {
                if !matches_mode(&self.incoming[4..self.end]) {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "expected 640x480 MJPEG",
                    ));
                }
                if let Some(start) = self.started.take().filter(|_| live) {
                    std::mem::swap(&mut self.latest, &mut self.incoming);
                    self.picture = Some((self.end, start + EXPIRY));
                }
                self.used = 0;
                self.end = 4;
            }
        }
        Ok(true)
    }

    fn frame(&mut self, now: Instant) -> (&[u8], Option<Instant>) {
        if let Some((end, expires)) = self.picture
            && expires > now
        {
            return (&self.latest[4..end], Some(expires));
        }
        self.picture = None;
        (BLACK, None)
    }
}

// The device subcommand is single-threaded. Consume shutdown through poll so
// that even an idle, unplugged gadget closes before the supervisor unbinds it.
fn termination_fd() -> io::Result<OwnedFd> {
    // SAFETY: the signal set is initialized before use, and a successful
    // signalfd(-1, ...) returns a new descriptor owned solely by this process.
    unsafe {
        let mut mask = std::mem::zeroed();
        libc::sigemptyset(&mut mask);
        libc::sigaddset(&mut mask, libc::SIGTERM);
        libc::sigaddset(&mut mask, libc::SIGINT);
        if libc::sigprocmask(libc::SIG_BLOCK, &mask, std::ptr::null_mut()) < 0 {
            return Err(io::Error::last_os_error());
        }
        let fd = libc::signalfd(-1, &mask, libc::SFD_CLOEXEC);
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(OwnedFd::from_raw_fd(fd))
    }
}

struct Listener(UnixListener);

impl Drop for Listener {
    fn drop(&mut self) {
        let _ = fs::remove_file(SOCKET);
    }
}

/// Supervised owner for as long as the USB configuration includes UVC.
pub fn device() -> io::Result<()> {
    // SAFETY: this dedicated command never spawns other threads or processes.
    if unsafe { libc::geteuid() } != 0 {
        return Err(io::Error::other("camera-device must run as root"));
    }
    unsafe { libc::umask(0o077) };
    let stop = termination_fd()?;
    // Lock before touching either the stale socket or the activating V4L2 fd.
    let lock = File::options()
        .write(true)
        .create(true)
        .truncate(false)
        .custom_flags(libc::O_NOFOLLOW)
        .open("/run/kvmferry-camera.lock")?;
    lock.try_lock().map_err(io::Error::other)?;
    match fs::symlink_metadata(SOCKET) {
        Ok(meta) if meta.file_type().is_socket() && meta.uid() == 0 => fs::remove_file(SOCKET)?,
        Ok(_) => return Err(io::Error::other("unexpected camera socket path")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
        Err(e) => return Err(e),
    }
    let mut video = Video::open()?;
    let listener = Listener(UnixListener::bind(SOCKET)?);
    listener.0.set_nonblocking(true)?;
    let mut sender: Option<Sender> = None;
    let mut due = Instant::now();
    ready()?;
    loop {
        let mut fds = [
            watch(stop.as_raw_fd(), libc::POLLIN),
            watch(video.fd(), video.interests()),
            watch(listener.0.as_raw_fd(), libc::POLLIN),
            watch(
                sender.as_ref().map_or(-1, |s| s.socket.as_raw_fd()),
                libc::POLLIN | libc::POLLRDHUP,
            ),
        ];
        let timeout = if video.writable() {
            due.saturating_duration_since(Instant::now())
                .as_nanos()
                .div_ceil(1_000_000) as i32
        } else {
            -1 // wait for a USB control event or returned output buffer
        };
        poll(&mut fds, timeout)?;
        if fds[0].revents != 0 {
            return Ok(());
        }
        if video.events(fds[1].revents)? {
            if let Some(s) = &mut sender {
                s.invalidate();
            }
            due = Instant::now();
        }
        if let Some(s) = &mut sender
            && fds[3].revents != 0
        {
            let closed = fds[3].revents & (libc::POLLHUP | libc::POLLRDHUP | libc::POLLERR) != 0;
            if closed
                || !s.receive(video.live(), Instant::now()).unwrap_or_else(|e| {
                    eprintln!("KVMferry camera sender: {e}");
                    false
                })
            {
                sender = None;
                due = Instant::now(); // replace the last picture at the first writable buffer
            }
        }
        if fds[2].revents != 0 {
            match listener.0.accept() {
                Ok((mut socket, _)) => {
                    socket.set_nonblocking(true)?;
                    let free = sender.is_none();
                    if socket.write_all(&[u8::from(free)]).is_ok() && free {
                        sender = Some(Sender::new(socket));
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                Err(e) => return Err(e),
            }
        }
        let now = Instant::now();
        if video.writable() && now >= due {
            let (frame, expires) = match &mut sender {
                Some(s) if video.live() => s.frame(now),
                _ => (BLACK, None),
            };
            video.queue(frame)?;
            due += PERIOD;
            if due <= now {
                due = now + PERIOD;
            }
            if let Some(limit) = expires {
                due = due.min(limit);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_wrong_mode_or_unbounded_length_before_publication() {
        assert!(matches_mode(BLACK));
        let mut wrong = BLACK.to_vec();
        let sof = wrong.windows(2).position(|w| w == [0xff, 0xc0]).unwrap();
        wrong[sof + 8] ^= 1;
        assert!(!matches_mode(&wrong));
        assert!(!matches_mode(&BLACK[..BLACK.len() - 2]));
        for len in [0, MAX_FRAME as u32 + 1, u32::MAX] {
            let (mut input, socket) = UnixStream::pair().unwrap();
            input.write_all(&len.to_be_bytes()).unwrap();
            let mut s = Sender::new(socket);
            assert_eq!(
                s.receive(true, Instant::now()).unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
    }

    #[test]
    fn blocked_output_keeps_only_the_latest_complete_picture() {
        let (mut input, socket) = UnixStream::pair().unwrap();
        let mut sender = Sender::new(socket);
        let now = Instant::now();
        let mut photo = BLACK.to_vec();
        photo.splice(2..2, [0xff, 0xfe, 0, 3, 0]);
        let header = (photo.len() as u32).to_be_bytes();
        for mark in [1, 2, 3] {
            photo[6] = mark;
            input.write_all(&header).unwrap();
            input.write_all(&photo).unwrap();
            assert!(sender.receive(true, now).unwrap());
            assert!(sender.receive(true, now).unwrap());
        }
        input.write_all(&header).unwrap();
        input.write_all(&photo[..5]).unwrap();
        assert!(sender.receive(true, now).unwrap());
        assert!(sender.receive(true, now).unwrap());
        assert_eq!(sender.frame(now).0, photo.as_slice());
        sender.invalidate();
        assert_eq!(sender.frame(now).0, BLACK);
    }
    #[test]
    fn fragmented_input_expires_from_first_byte_and_never_crosses_streams() {
        let (mut input, socket) = UnixStream::pair().unwrap();
        let mut s = Sender::new(socket);
        let start = Instant::now();
        let mut photo = BLACK.to_vec();
        // A JPEG comment distinguishes this synthetic picture from privacy black.
        photo.splice(2..2, [0xff, 0xfe, 0, 3, 42]);
        let header = (photo.len() as u32).to_be_bytes();
        for reset in [false, true] {
            input.write_all(&header[..2]).unwrap();
            assert!(s.receive(true, start).unwrap());
            input.write_all(&header[2..]).unwrap();
            input.write_all(&photo).unwrap();
            if reset {
                s.invalidate();
            }
            let later = start + Duration::from_millis(200);
            assert!(s.receive(true, later).unwrap());
            assert!(s.receive(true, later).unwrap());
            assert_eq!(s.frame(later).0, if reset { BLACK } else { &photo });
            assert_eq!(s.frame(start + EXPIRY).0, BLACK);
        }
        drop(input);
        assert!(!s.receive(true, start).unwrap());
    }
}
