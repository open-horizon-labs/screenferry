//! Gadget playback feeds the host's microphone; capture receives its speakers.
//! Use the PCM fd directly: a static musl binary can't load the board's libasound,
//! and a pipe to aplay would queue old speech while the USB endpoint is idle.
use std::fs::{self, File};
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::{AsFd, AsRawFd};
use std::os::unix::fs::OpenOptionsExt;
use std::time::{Duration, Instant};

const QUANTUM: Duration = Duration::from_millis(20);
const BYTES: usize = 960 * 2; // 48 kHz, mono S16_LE
const PERIOD: usize = BYTES / 2; // 10 ms; u_audio requires at least four periods
const RING: Duration = Duration::from_millis(40);
const USB_CHECK: Duration = Duration::from_millis(250);

// f_uac1.c (original) and f_uac2.c (Go) provide the driver and short name.
// ALSA strips punctuation from the default id. Never fall back to another card.
fn card_number(cards: &str, original: bool) -> Option<u32> {
    let (expected_id, expected_description) = if original {
        ("UAC1Gadget", "UAC1_Gadget - UAC1_Gadget")
    } else {
        ("UAC2Gadget", "UAC2_Gadget - UAC2_Gadget")
    };
    cards.lines().find_map(|line| {
        let (index, rest) = line.split_once('[')?;
        let (id, description) = rest.split_once("]:")?;
        if id.trim() != expected_id || description.trim() != expected_description {
            return None;
        }
        index.trim().parse().ok()
    })
}

fn gadget() -> io::Result<u32> {
    card_number(&fs::read_to_string("/proc/asound/cards")?, super::ORIGINAL)
        .ok_or_else(|| io::Error::new(ErrorKind::NotFound, "no matching USB audio gadget card"))
}

/// Exercise the actual duplex format on the bench without transferring samples.
pub fn probe() -> io::Result<()> {
    let _playback = open_pcm(false)?;
    let _capture = open_pcm(true)?;
    Ok(())
}

// Linux <sound/asound.h>, snd_pcm_hw_params. The three active masks are
// ACCESS, FORMAT, SUBFORMAT; the twelve intervals start at SAMPLE_BITS (8).
#[repr(C)]
struct HwParams {
    flags: u32,
    masks: [[u32; 8]; 3],
    reserved_masks: [[u32; 8]; 5],
    intervals: [[u32; 3]; 12],
    reserved_intervals: [[u32; 3]; 9],
    rmask: u32,
    results: [u32; 5],
    fifo_size: libc::c_ulong,
    reserved: [u8; 64],
}

// The ioctl encodes sizeof(snd_pcm_hw_params). Only fifo_size (unsigned long)
// changes width between Sipeed's ARMv7 4.19 and RISC-V 64-bit 5.10 UAPI.
const _: () = {
    assert!(std::mem::offset_of!(HwParams, fifo_size) == 536);
    let bytes = if cfg!(target_pointer_width = "32") {
        604
    } else {
        608
    };
    assert!(size_of::<HwParams>() == bytes);
};

const PCM: u32 = b'A' as u32;
const PREPARE: libc::Ioctl = libc::_IO(PCM, 0x40);
const START: libc::Ioctl = libc::_IO(PCM, 0x42);
const DROP: libc::Ioctl = libc::_IO(PCM, 0x43);

fn command(pcm: &File, op: libc::Ioctl) -> io::Result<()> {
    // SAFETY: PREPARE, START and DROP take no pointer argument.
    if unsafe { libc::ioctl(pcm.as_raw_fd(), op, 0) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn open_pcm(capture: bool) -> io::Result<File> {
    let card = gadget()?;
    let direction = if capture { 'c' } else { 'p' };
    let pcm = File::options()
        .read(capture)
        .write(!capture)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(format!("/dev/snd/pcmC{card}D0{direction}"))?;
    // Don't configure or transfer through a reused card number during a rebind.
    if gadget()? != card {
        return Err(io::Error::other("USB audio gadget changed during open"));
    }

    // SAFETY: all fields are integers or arrays of integers. Only reserved and
    // output fields and unset mask bits stay zero.
    let mut params: HwParams = unsafe { std::mem::zeroed() };
    params.rmask = u32::MAX;
    params.masks[0][0] = 1 << 3; // RW_INTERLEAVED
    params.masks[1][0] = 1 << 2; // S16_LE
    params.masks[2][0] = 1; // STD
    params.intervals.fill([0, u32::MAX, 0]);
    for (index, value) in [(10, 1), (11, 48_000), (13, PERIOD as u32 / 2), (15, 4)] {
        // CHANNELS, RATE, PERIOD_SIZE (frames), PERIODS; closed integer intervals.
        params.intervals[index - 8] = [value, value, 1 << 2];
    }
    let hw_params = libc::_IOWR::<HwParams>(PCM, 0x11);
    // SAFETY: the ioctl size and the writable argument both use the C layout above.
    if unsafe { libc::ioctl(pcm.as_raw_fd(), hw_params, &mut params) } < 0 {
        return Err(io::Error::last_os_error());
    }
    command(&pcm, PREPARE)?;
    if capture {
        command(&pcm, START)?;
    }
    Ok(pcm)
}

fn input_ready(input: &File, deadline: Instant) -> io::Result<bool> {
    let mut event = libc::pollfd {
        fd: input.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    loop {
        let wait = deadline.saturating_duration_since(Instant::now());
        let ms = wait.as_nanos().div_ceil(1_000_000) as i32;
        // SAFETY: event describes one live descriptor. HUP also wakes us on EOF.
        let result = unsafe { libc::poll(&mut event, 1, ms) };
        if result >= 0 {
            return Ok(result != 0);
        }
        let e = io::Error::last_os_error();
        if e.kind() != ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

fn check_usb(last: &mut Instant) -> io::Result<()> {
    if last.elapsed() >= USB_CHECK {
        if super::usb_state()? != "configured" {
            return Err(io::Error::other("USB audio disconnected"));
        }
        *last = Instant::now();
    }
    Ok(())
}

fn mic(mut pcm: File, mut input: File) -> io::Result<()> {
    // Prime with a silent period on startup or underrun to absorb arrival jitter.
    let mut packet = [0; PERIOD + BYTES];
    let mut offset = PERIOD;
    let mut started = Instant::now();
    let mut checked = started;
    let mut expires = None;
    loop {
        let ready = input_ready(&input, expires.unwrap_or(checked + USB_CHECK))?;
        check_usb(&mut checked)?;
        if expires.is_some_and(|deadline| Instant::now() >= deadline) {
            // No complete input for a ring's duration: don't replay it on resume.
            command(&pcm, DROP)?;
            command(&pcm, PREPARE)?;
            expires = None;
        }
        if !ready {
            continue;
        }
        let n = input.read(&mut packet[offset..])?;
        if n == 0 {
            return Ok(());
        }
        if offset == PERIOD {
            started = Instant::now();
        }
        offset += n;
        if offset != packet.len() {
            continue;
        }
        offset = PERIOD;
        if started.elapsed() >= RING {
            continue; // discard the entire stale quantum, preserving sample alignment
        }
        if expires.is_some() {
            match pcm.write(&packet[PERIOD..]) {
                Ok(BYTES) => {
                    expires = Some(Instant::now() + RING);
                    continue;
                }
                Ok(_) => (),
                Err(e) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::BrokenPipe) => (),
                Err(e) => return Err(e),
            }
            // Short/full means the host stopped reading or input arrived in a
            // burst. Flush the kernel ring too, then keep only the newest packet.
            command(&pcm, DROP)?;
            command(&pcm, PREPARE)?;
        }
        pcm.write_all(&packet)?;
        expires = Some(Instant::now() + RING);
    }
}

fn capture_packet(pcm: &mut impl Read, packet: &mut [u8; BYTES]) -> io::Result<()> {
    let n = match pcm.read(packet) {
        Ok(n) => n,
        Err(e) if e.kind() == ErrorKind::WouldBlock => 0,
        Err(e) => return Err(e),
    };
    packet[n..].fill(0);
    Ok(())
}

fn speaker(mut pcm: File, input: File, mut output: File) -> io::Result<()> {
    // An idle altsetting delivers no interrupts. Keep a wall clock for silence,
    // and never let a stalled SSH writer prevent teardown on control-pipe EOF.
    let fd = output.as_raw_fd();
    // SAFETY: stdout is this command's dedicated pipe, alive through both calls.
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    let mut packet = [0; BYTES];
    let mut checked = Instant::now();
    let mut next = checked + QUANTUM;
    while !input_ready(&input, next)? {
        check_usb(&mut checked)?;
        if let Err(e) = capture_packet(&mut pcm, &mut packet) {
            if e.kind() != ErrorKind::BrokenPipe {
                return Err(e);
            }
            command(&pcm, PREPARE)?;
            command(&pcm, START)?;
            packet.fill(0);
        }
        output.write_all(&packet)?;
        next += QUANTUM;
        if next <= Instant::now() {
            next = Instant::now() + QUANTUM;
        }
    }
    Ok(())
}

pub fn serve(role: &str) -> io::Result<()> {
    let capture = match role {
        "mic" => false,
        "speaker" => true,
        _ => {
            return Err(io::Error::new(
                ErrorKind::InvalidInput,
                "unknown audio role",
            ));
        }
    };
    let pcm = open_pcm(capture)?;
    let input = File::from(io::stdin().as_fd().try_clone_to_owned()?);
    let mut output = File::from(io::stdout().as_fd().try_clone_to_owned()?);
    output.write_all(b"READY\n")?;
    if capture {
        speaker(pcm, input, output)
    } else {
        mic(pcm, input)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixStream;

    #[test]
    fn selects_only_the_boards_own_gadget() {
        let others = " 0 [cv182xaadc     ]: cv182xa_adc - cv182xa_adc\n\
                      1 [UAC1Gadget     ]: USB-Audio - UAC1_Gadget\n\
                      2 [UAC1Gadget_1   ]: UAC1_Gadget - UAC1_Gadget\n\
                      3 [Lt7911EXC      ]: Lontium_Lt7911E - Lontium Lt7911EXC\n\
                      4 [Audio          ]: Axera_Audio - Axera Audio\n\
                      5 [UAC2Gadget     ]: USB-Audio - UAC2_Gadget\n\
                      6 [UAC2Gadget_1   ]: UAC2_Gadget - UAC2_Gadget\n";
        assert_eq!(card_number(others, true), None);
        assert_eq!(card_number(others, false), None);
        let original = "12 [UAC1Gadget     ]: UAC1_Gadget - UAC1_Gadget\n";
        let go = " 7 [UAC2Gadget     ]: UAC2_Gadget - UAC2_Gadget\n";
        assert_eq!(card_number(original, false), None);
        assert_eq!(card_number(go, true), None);
        let cards = format!("{others}{go}{original}");
        assert_eq!(card_number(&cards, true), Some(12));
        assert_eq!(card_number(&cards, false), Some(7));
    }

    #[test]
    fn idle_and_partial_capture_never_repeat_old_audio() {
        let (mut src, mut sink) = UnixStream::pair().unwrap();
        sink.set_nonblocking(true).unwrap();
        let mut packet = [0xff; BYTES];
        src.write_all(&[1, 2, 3, 4]).unwrap();
        capture_packet(&mut sink, &mut packet).unwrap();
        assert_eq!(&packet[..4], &[1, 2, 3, 4]);
        assert!(packet[4..].iter().all(|&x| x == 0));
        capture_packet(&mut sink, &mut packet).unwrap();
        assert_eq!(packet, [0; BYTES]);
    }

    #[test]
    fn speaker_stops_on_control_eof_even_without_samples() {
        let (tx, rx) = std::io::pipe().unwrap();
        let input = File::from(rx.as_fd().try_clone_to_owned().unwrap());
        assert!(!input_ready(&input, Instant::now()).unwrap());
        drop(tx);
        assert!(input_ready(&input, Instant::now()).unwrap());
    }
}
