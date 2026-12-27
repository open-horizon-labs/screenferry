//! Linux videodev2.h + g_uvc.h, single-plane MMAP output only. Derive ioctl
//! numbers from the native ABI (including musl's signed request argument).
use super::control::{Controls, Response};
use super::{HEIGHT, MAX_FRAME, WIDTH};
use std::fs::{self, File};
use std::io;
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::Path;

const FUNCTION: &str = "/sys/kernel/config/usb_gadget/g0/functions/uvc.kvmferry";
const OUTPUT: u32 = 2;
const MMAP: u32 = 1;
const MJPEG: u32 = u32::from_le_bytes(*b"MJPG");
const CONNECT: u32 = 0x0800_0000;
const DISCONNECT: u32 = CONNECT + 1;
const STREAMON: u32 = CONNECT + 2;
const STREAMOFF: u32 = CONNECT + 3;
const SETUP: u32 = CONNECT + 4;
const DATA: u32 = CONNECT + 5;

#[repr(C)]
#[derive(Default)]
struct Capability {
    driver: [u8; 16],
    card: [u8; 32],
    bus: [u8; 32],
    version: u32,
    capabilities: u32,
    device_caps: u32,
    reserved: [u32; 3],
}

impl Capability {
    fn is_gadget(&self) -> bool {
        const DEVICE_CAPS: u32 = 0x8000_0000;
        const OUTPUT_STREAMING: u32 = 0x0400_0002;
        const CAPTURE_OR_M2M: u32 = 0x0000_d001;
        let flags = if self.capabilities & DEVICE_CAPS != 0 {
            self.device_caps
        } else {
            self.capabilities
        };
        self.driver.starts_with(b"g_uvc\0")
            && flags & (OUTPUT_STREAMING | CAPTURE_OR_M2M) == OUTPUT_STREAMING
    }
}

#[repr(C)]
struct Format {
    kind: u32,
    // The 200-byte format union also contains a window with a pointer.
    align: [usize; 0],
    width: u32,
    height: u32,
    fourcc: u32,
    field: u32,
    stride: u32,
    size: u32,
    rest: [u32; 44],
}

#[repr(C)]
#[derive(Default)]
struct Buffer {
    index: u32,
    kind: u32,
    used: u32,
    flags: u32,
    field: u32,
    timestamp: [libc::c_long; 2],
    timecode: [u32; 4],
    sequence: u32,
    memory: u32,
    // MMAP uses the first four bytes of the pointer-sized memory union.
    address: usize,
    length: u32,
    reserved: [u32; 2],
}

impl Buffer {
    fn output() -> Self {
        Self {
            kind: OUTPUT,
            memory: MMAP,
            ..Self::default()
        }
    }
}

#[repr(C)]
struct Event {
    kind: u32,
    align: [u64; 0], // v4l2_event_ctrl contains a signed 64-bit value
    data: [u8; 64],
    pending_sequence: [u32; 2],
    timestamp: [libc::c_long; 2],
    id_reserved: [u32; 9],
}

// Go's 4.19 kernel uses time32 even with a time64 musl. Keep kernel longs
// above, not libc::{timeval,timespec}. Enforce ARM EABI in cross-builds too.
#[cfg(target_arch = "arm")]
const _: () = {
    use std::mem::offset_of;
    assert!(offset_of!(Format, width) == 4);
    assert!(offset_of!(Buffer, address) == 52);
    assert!(offset_of!(Event, data) == 8);
    assert!(libc::_IOWR::<Format>(b'V' as u32, 5) as u32 == 0xc0cc_5605);
    assert!(libc::_IOWR::<Buffer>(b'V' as u32, 9) as u32 == 0xc044_5609);
    assert!(libc::_IOR::<Event>(b'V' as u32, 89) as u32 == 0x8080_5659);
};

macro_rules! command {
    ($name:ident, $direction:ident, $group:literal, $nr:literal, $ty:ty) => {
        fn $name(file: &File, arg: &mut $ty) -> io::Result<()> {
            let cmd = libc::$direction::<$ty>($group as u32, $nr);
            // SAFETY: the argument has the exact UAPI layout encoded in cmd;
            // all pointers used by these commands are valid during the call.
            if unsafe { libc::ioctl(file.as_raw_fd(), cmd, arg as *mut $ty) } < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(()) // The vendor driver can return positive counts on success.
        }
    };
}

command!(query_cap, _IOR, b'V', 0, Capability);
command!(set_format, _IOWR, b'V', 5, Format);
command!(request_buffers, _IOWR, b'V', 8, [u32; 5]);
command!(query_buffer, _IOWR, b'V', 9, Buffer);
command!(queue_buffer, _IOWR, b'V', 15, Buffer);
command!(dequeue_buffer, _IOWR, b'V', 17, Buffer);
command!(stream_on, _IOW, b'V', 18, u32);
command!(stream_off, _IOW, b'V', 19, u32);
command!(dequeue_event, _IOR, b'V', 89, Event);
command!(subscribe, _IOW, b'V', 90, [u32; 8]);
command!(respond, _IOW, b'U', 1, Response);

fn find_output() -> io::Result<File> {
    // Opening even a second g_uvc handle toggles the *whole* composite on
    // this kernel. Never probe /dev/video* by opening arbitrary camera nodes.
    let mut found = None;
    for entry in fs::read_dir("/sys/class/video4linux")? {
        let entry = entry?;
        let name = entry.file_name();
        let Some(number) = name.to_str().and_then(|s| s.strip_prefix("video")) else {
            continue;
        };
        if number.parse::<u32>().is_err() {
            continue;
        }
        match fs::read_to_string(entry.path().join("function_name")) {
            Ok(function) if function.trim() == "uvc.kvmferry" => (),
            Ok(_) => continue,
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e),
        }
        if found.replace(entry).is_some() {
            return Err(io::Error::other("ambiguous uvc.kvmferry video outputs"));
        }
    }
    let entry = found.ok_or_else(|| io::Error::other("no uvc.kvmferry video output"))?;
    let path = Path::new("/dev").join(entry.file_name());
    let meta = fs::symlink_metadata(&path)?;
    let dev = meta.rdev();
    let expected = format!("{}:{}", libc::major(dev), libc::minor(dev));
    if !meta.file_type().is_char_device()
        || fs::read_to_string(entry.path().join("dev"))?.trim() != expected
    {
        return Err(io::Error::other("UVC device node does not match sysfs"));
    }
    File::options()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)
}

fn interface(name: &str) -> io::Result<u8> {
    fs::read_to_string(Path::new(FUNCTION).join(name).join("bInterfaceNumber"))?
        .trim()
        .parse()
        .map_err(io::Error::other)
}

pub(super) struct Video {
    file: File,
    controls: Controls,
    mapping: *mut libc::c_void,
    axera: bool,
    streaming: bool,
    queued: bool,
}

impl Video {
    pub fn open() -> io::Result<Self> {
        // The Go's DWC3 FIFO supports a smaller packet than the original's
        // DWC2. Negotiate the endpoint actually bound by configfs.
        let packet = fs::read_to_string(Path::new(FUNCTION).join("streaming_maxpacket"))?
            .trim()
            .parse::<u32>()
            .map_err(io::Error::other)?;
        if !matches!(packet, 512 | 1024) {
            return Err(io::Error::other("unexpected UVC isochronous packet size"));
        }
        let controls = Controls::new(interface("control")?, interface("streaming")?, packet);
        // Sipeed exposes streaming_mult only for CONFIG_ARCH_AXERA.
        let axera = Path::new(FUNCTION).join("streaming_mult").try_exists()?;
        let file = find_output()?;
        let mut caps = Capability::default();
        query_cap(&file, &mut caps)?;
        if !caps.is_gadget() {
            return Err(io::Error::other("expected g_uvc streaming output only"));
        }
        // Go activates the composite on SETUP subscription. Have every other
        // event (especially the OUT data phase) subscribed before that point.
        for kind in [CONNECT, DISCONNECT, STREAMON, STREAMOFF, DATA, SETUP] {
            subscribe(&file, &mut [kind, 0, 0, 0, 0, 0, 0, 0])?;
        }
        let mut format = Format {
            kind: OUTPUT,
            align: [],
            width: WIDTH,
            height: HEIGHT,
            fourcc: MJPEG,
            field: 1, // V4L2_FIELD_NONE
            stride: 0,
            size: MAX_FRAME as u32,
            rest: [0; 44],
        };
        set_format(&file, &mut format)?;
        if (format.width, format.height, format.fourcc, format.size)
            != (WIDTH, HEIGHT, MJPEG, MAX_FRAME as u32)
        {
            return Err(io::Error::other("UVC rejected MJPEG profile"));
        }
        let mapping = Self::allocate(&file)?;
        Ok(Self {
            file,
            controls,
            mapping,
            axera,
            streaming: false,
            queued: false,
        })
    }

    fn allocate(file: &File) -> io::Result<*mut libc::c_void> {
        // A single buffer in flight: a stalled USB host must never accumulate
        // pictures. The vendor g_uvc queue has no minimum buffer count.
        request_buffers(file, &mut [1, OUTPUT, MMAP, 0, 0])?;
        let mut buf = Buffer::output();
        query_buffer(file, &mut buf)?;
        if buf.length < MAX_FRAME as u32 {
            return Err(io::Error::other("UVC output buffer too small"));
        }
        let offset = u32::from_ne_bytes(buf.address.to_ne_bytes()[..4].try_into().unwrap());
        // SAFETY: QUERYBUF supplies the offset and the range is within its
        // length. Video uniquely owns this mapping until Drop.
        let mapping = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                MAX_FRAME,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                file.as_raw_fd(),
                offset as libc::off_t,
            )
        };
        if mapping == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        Ok(mapping)
    }

    pub fn fd(&self) -> RawFd {
        self.file.as_raw_fd()
    }

    pub fn interests(&self) -> i16 {
        libc::POLLPRI | if self.queued { libc::POLLOUT } else { 0 }
    }

    pub fn writable(&self) -> bool {
        self.streaming && !self.queued
    }

    pub fn live(&self) -> bool {
        self.streaming && self.controls.committed
    }

    fn stop(&mut self) -> io::Result<()> {
        if self.streaming {
            stream_off(&self.file, &mut { OUTPUT })?;
            self.streaming = false;
            self.queued = false;
        }
        Ok(())
    }

    fn host_stopped(&mut self) -> io::Result<()> {
        if !self.axera {
            return self.stop();
        }
        // Sipeed fd3114bf's stop_work drains vb2 *before* reporting the
        // event. Another STREAMOFF can disable an already restarted DWC3 EP.
        self.streaming = false;
        if self.queued {
            self.queued = false;
            let mut buf = Buffer::output();
            query_buffer(&self.file, &mut buf)?;
            if buf.flags & 0x02 != 0 {
                // QBUF raced the kernel's drain and queued into a stopped
                // vb2 queue. Reallocate before STREAMON can send that frame.
                self.unmap();
                self.mapping = Self::allocate(&self.file)?;
            }
        }
        Ok(())
    }

    fn unmap(&mut self) {
        let mapping = std::mem::replace(&mut self.mapping, libc::MAP_FAILED);
        if mapping != libc::MAP_FAILED {
            // SAFETY: exactly the original mapping, unmapped once before close.
            unsafe { libc::munmap(mapping, MAX_FRAME) };
        }
    }

    // Return true on stream boundaries so even a rapid stop/start in one
    // poll cycle invalidates both complete and partially assembled pictures.
    pub fn events(&mut self, ready: i16) -> io::Result<bool> {
        let mut reset = false;
        if ready & libc::POLLPRI != 0 {
            loop {
                // SAFETY: Event contains only integers and byte arrays.
                let mut event: Event = unsafe { std::mem::zeroed() };
                match dequeue_event(&self.file, &mut event) {
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                    result => result?,
                }
                match event.kind {
                    CONNECT | DISCONNECT => {
                        self.host_stopped()?;
                        let speed = u32::from_ne_bytes(event.data[..4].try_into().unwrap());
                        self.controls.reset(speed);
                        reset = true;
                    }
                    STREAMON => {
                        // VIDIOC_STREAMON completes the host's delayed SET_INTERFACE.
                        // Never wait for a sender before acknowledging it.
                        match stream_on(&self.file, &mut { OUTPUT }) {
                            Ok(()) => self.streaming = true,
                            Err(e) if disconnected(&e) => self.host_stopped()?,
                            Err(e) => return Err(e),
                        }
                        reset = true;
                    }
                    STREAMOFF => {
                        self.host_stopped()?;
                        reset = true;
                    }
                    SETUP => {
                        let mut reply = self.controls.setup(&event.data);
                        if let Err(e) = respond(&self.file, &mut reply)
                            && !disconnected(&e)
                        {
                            return Err(e);
                        }
                    }
                    DATA => self.controls.data(&event.data),
                    _ => (),
                }
            }
        }
        if self.queued && ready & (libc::POLLOUT | libc::POLLERR) != 0 {
            match dequeue_buffer(&self.file, &mut Buffer::output()) {
                Ok(()) => self.queued = false,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                // vb2 returns POLLERR and DQBUF EINVAL in the small window
                // between the Go kernel draining the queue and posting STOP.
                Err(e)
                    if disconnected(&e)
                        || (self.axera && e.raw_os_error() == Some(libc::EINVAL)) =>
                {
                    self.host_stopped()?;
                    reset = true;
                }
                Err(e) => return Err(e),
            }
        }
        if ready & (libc::POLLHUP | libc::POLLNVAL | libc::POLLERR) != 0 && !reset {
            return Err(io::Error::other("UVC device lost"));
        }
        Ok(reset)
    }

    pub fn queue(&mut self, jpeg: &[u8]) -> io::Result<()> {
        assert!(self.writable() && jpeg.len() <= MAX_FRAME);
        // SAFETY: writable() means the driver no longer owns this buffer.
        // The source is ordinary, non-overlapping sender or privacy-frame data.
        unsafe {
            std::ptr::copy_nonoverlapping(jpeg.as_ptr(), self.mapping.cast(), jpeg.len());
        }
        let mut buf = Buffer::output();
        buf.used = jpeg.len() as u32;
        match queue_buffer(&self.file, &mut buf) {
            Ok(()) => self.queued = true,
            Err(e) if disconnected(&e) => self.host_stopped()?,
            Err(e) => return Err(e),
        }
        Ok(())
    }
}

fn disconnected(e: &io::Error) -> bool {
    matches!(
        e.raw_os_error(),
        Some(libc::ENODEV | libc::ESHUTDOWN | libc::ECONNRESET)
    )
}

impl Drop for Video {
    fn drop(&mut self) {
        let _ = self.stop();
        self.unmap();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capture_mixed_and_non_gadget_nodes_are_not_outputs() {
        let mut caps = Capability {
            capabilities: 0x8400_0003,
            device_caps: 0x0400_0002,
            ..Capability::default()
        };
        assert!(!caps.is_gadget());
        caps.driver[..5].copy_from_slice(b"g_uvc");
        assert!(caps.is_gadget());
        for bits in [0x0400_0001, 0x0400_0003, 0x0400_1002, 0x0400_4002, 2] {
            caps.device_caps = bits;
            assert!(!caps.is_gadget());
        }
    }

    #[test]
    #[cfg(target_pointer_width = "64")]
    fn linux_lp64_ioctl_layout() {
        use std::mem::{offset_of, size_of};
        assert_eq!(size_of::<Capability>(), 104);
        assert_eq!(size_of::<Format>(), 208);
        assert_eq!(offset_of!(Format, width), 8);
        assert_eq!(size_of::<Buffer>(), 88);
        assert_eq!(offset_of!(Buffer, address), 64);
        assert_eq!(size_of::<Event>(), 136);
        assert_eq!(offset_of!(Event, data), 8);
        assert_eq!(size_of::<Response>(), 64);
    }
}
