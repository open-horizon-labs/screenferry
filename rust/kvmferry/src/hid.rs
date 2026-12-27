//! NanoKVM-Go input-router v1 (`server/service/inputrouter/protocol.go`).

use screenferry_core::input::{Report, State};
use std::io;
use std::time::Instant;

pub struct Hid {
    input: State,
    router: Router,
}

impl Hid {
    pub fn new(mask: u8) -> Self {
        Self {
            input: State::new(mask),
            router: Router {
                start: Instant::now(),
                sequence: 0,
            },
        }
    }

    pub fn event(
        &mut self,
        record: [u8; 7],
        send: impl FnMut(&[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        self.input.event(record, self.router.encoder(send))
    }

    pub fn release(&mut self, send: impl FnMut(&[u8]) -> io::Result<()>) -> io::Result<()> {
        self.input.release(self.router.encoder(send))
    }
}

struct Router {
    start: Instant,
    sequence: u32,
}

impl Router {
    fn encoder(
        &mut self,
        mut send: impl FnMut(&[u8]) -> io::Result<()>,
    ) -> impl FnMut(Report) -> io::Result<()> {
        move |report| {
            const VIRTUAL_KEYBOARD: u8 = 16;
            const VIRTUAL_POINTER: u8 = 17;
            const HEADER: usize = 1 + 12; // WebSocket message type + router header
            let mut frame = [0; HEADER + 8];
            let payload = &mut frame[HEADER..];
            let (source, kind, size) = match report {
                Report::Keyboard(keys) => {
                    payload.copy_from_slice(&keys);
                    (VIRTUAL_KEYBOARD, 1, 8)
                }
                Report::Absolute {
                    buttons,
                    x,
                    y,
                    wheel,
                } => {
                    payload[0] = buttons;
                    payload[1..3].copy_from_slice(&x.to_le_bytes());
                    payload[3..5].copy_from_slice(&y.to_le_bytes());
                    payload[5..7].copy_from_slice(&wheel.to_le_bytes());
                    (VIRTUAL_POINTER, 3, 7)
                }
                Report::ReleaseAbsolute => {
                    payload[0] = 1 << 1; // Only our absolute route, no coordinates.
                    (VIRTUAL_POINTER, 6, 1)
                }
            };
            self.sequence = self.sequence.wrapping_add(1);
            let captured_ms = self.start.elapsed().as_millis() as u32;
            frame[..5].copy_from_slice(&[3, 1, source, kind, 0]);
            frame[5..9].copy_from_slice(&self.sequence.to_le_bytes());
            frame[9..13].copy_from_slice(&captured_ms.to_le_bytes());
            send(&frame[..HEADER + size])
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn feed(mask: u8, records: &[[u8; 7]]) -> Vec<Vec<u8>> {
        let mut hid = Hid::new(mask);
        let mut frames = Vec::new();
        let mut send = |frame: &[u8]| {
            frames.push(frame.to_vec());
            Ok(())
        };
        for &record in records {
            hid.event(record, &mut send).unwrap();
        }
        hid.release(send).unwrap();
        frames
    }

    const CTRL: [u8; 7] = [17, 0, 29, 0, 0, 0, 0];
    const LEFT: [u8; 7] = [1, 0x12, 0x34, 0xab, 0xcd, 0, 0];
    const BLUR: [u8; 7] = [4, 0, 0, 0, 0, 0, 0];

    #[test]
    fn blur_releases_chord_and_drag_once_without_a_coordinate_then_starts_clean() {
        let frames = feed(
            3,
            &[
                CTRL,
                [17, 0, 47, 0, 0, 0, 0], // V
                LEFT,
                BLUR,
                BLUR,
                [2, 0, 0, 0, 0, 0, 0], // stale button up
                [17, 0, 30, 0, 0, 0, 0],
            ],
        );
        assert_eq!(frames.len(), 7);
        assert_eq!(&frames[1][..9], &[3, 1, 16, 1, 0, 2, 0, 0, 0]);
        assert_eq!(&frames[1][13..], &[1, 0, 25, 0, 0, 0, 0, 0]);
        assert_eq!(&frames[2][..9], &[3, 1, 17, 3, 0, 3, 0, 0, 0]);
        assert_eq!(&frames[2][13..], &[1, 0x34, 0x12, 0xcd, 0xab, 0, 0]);
        assert_eq!(&frames[3][13..], &[0; 8]);
        assert_eq!(&frames[4][..9], &[3, 1, 17, 6, 0, 5, 0, 0, 0]);
        assert_eq!(&frames[4][13..], &[2]);
        assert_eq!(&frames[5][13..], &[0, 0, 4, 0, 0, 0, 0, 0]);
        assert_eq!(&frames[6][13..], &[0; 8]);
    }

    #[test]
    fn masks_gate_events_and_disconnect_cleanup_independently() {
        let records = [CTRL, LEFT];
        assert!(feed(0, &records).is_empty());
        let keyboard = feed(1, &records);
        assert_eq!(keyboard.len(), 2);
        assert_eq!(&keyboard[0][13..], &[1, 0, 0, 0, 0, 0, 0, 0]);
        assert_eq!(&keyboard[1][13..], &[0; 8]);
        let mouse = feed(2, &records);
        assert_eq!(mouse.len(), 2);
        assert_eq!(&mouse[0][13..], &[1, 0x34, 0x12, 0xcd, 0xab, 0, 0]);
        assert_eq!(&mouse[1][13..], &[2]);
    }

    #[test]
    fn drag_preserves_buttons_across_full_range_motion_and_signed_wheel() {
        let frames = feed(
            2,
            &[
                [8, 0, 1, 0, 2, 0, 0],
                [19, 0, 1, 0, 2, 0, 0],
                [0, 255, 255, 0, 0, 0, 0],
                [3, 0, 1, 0, 2, 255, 254],
                [9, 0, 1, 0, 2, 0, 0],
                [3, 0, 1, 0, 2, 0, 1],
                [20, 0, 1, 0, 2, 0, 0],
                [3, 0, 1, 0, 2, 128, 0],
            ],
        );
        assert_eq!(&frames[2][13..], &[6, 255, 255, 0, 0, 0, 0]);
        assert_eq!(&frames[3][13..], &[6, 1, 0, 2, 0, 2, 0]);
        assert_eq!(&frames[5][13..], &[4, 1, 0, 2, 0, 255, 255]);
        assert_eq!(&frames[7][13..], &[0, 1, 0, 2, 0, 255, 127]);
        assert_eq!(&frames[8][13..], &[2]);
    }

    #[test]
    fn unsupported_records_do_not_move_pointer_or_acquire_a_route() {
        let frames = feed(
            3,
            &[
                [17, 1, 30, 0, 0, 0, 0], // must not truncate to KEY_A
                [17, 0, 0, 0, 0, 0, 4],  // fleet key
                [19, 0, 0, 0, 0, 0, 3],  // fleet roles, not middle click
                [10, 0, 1, 0, 2, 0, 1],  // horizontal wheel
                [255; 7],
                BLUR,
            ],
        );
        assert!(frames.is_empty());
    }
}
