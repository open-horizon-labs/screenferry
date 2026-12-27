//! Stock WebSocket input reports for NanoKVM-Go and the original NanoKVM.

use screenferry_core::input::{Report, State};
use std::io;
use std::time::Instant;

pub struct Hid {
    input: State,
    protocol: Protocol,
}

impl Hid {
    pub fn new(mask: u8) -> Self {
        Self {
            input: State::new(mask),
            protocol: Protocol::Go(Router {
                start: Instant::now(),
                sequence: 0,
            }),
        }
    }

    pub fn legacy(mask: u8) -> Self {
        Self {
            input: State::new(mask),
            protocol: Protocol::Legacy(Legacy { drag: None }),
        }
    }

    pub fn event(
        &mut self,
        record: [u8; 7],
        send: impl FnMut(&[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        self.input.event(record, self.protocol.encoder(send))
    }

    pub fn release(&mut self, send: impl FnMut(&[u8]) -> io::Result<()>) -> io::Result<()> {
        self.input.release(self.protocol.encoder(send))
    }
}

enum Protocol {
    Go(Router),
    Legacy(Legacy),
}

impl Protocol {
    fn encoder(
        &mut self,
        mut send: impl FnMut(&[u8]) -> io::Result<()>,
    ) -> impl FnMut(Report) -> io::Result<()> {
        move |report| match self {
            Self::Go(router) => router.send(report, &mut send),
            Self::Legacy(legacy) => legacy.send(report, &mut send),
        }
    }
}

// NanoKVM 2.5.4: server/service/ws/client.go dispatches raw HID reports.
// Unlike the Go, it has no coordinate-free absolute route release.
struct Legacy {
    drag: Option<[u8; 4]>,
}

impl Legacy {
    fn send(
        &mut self,
        report: Report,
        send: impl FnOnce(&[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        match report {
            Report::Keyboard(keys) => {
                let mut frame = [0; 9];
                frame[0] = 1;
                frame[1..].copy_from_slice(&keys);
                send(&frame)
            }
            Report::Absolute {
                buttons,
                x,
                y,
                wheel,
            } => {
                // sipeed/NanoKVM 2.5.4 web/src/lib/mouse.ts and S03usbhid:
                // 0..32767 little-endian axes, signed wheel -127..127.
                let [xl, xh] = (x >> 1).to_le_bytes();
                let [yl, yh] = (y >> 1).to_le_bytes();
                send(&[2, buttons, xl, xh, yl, yh, wheel.clamp(-127, 127) as u8])?;
                self.drag = (buttons != 0).then_some([xl, xh, yl, yh]);
                Ok(())
            }
            Report::ReleaseAbsolute => {
                if let Some([xl, xh, yl, yh]) = self.drag {
                    send(&[2, 0, xl, xh, yl, yh, 0])?;
                    self.drag = None;
                }
                Ok(())
            }
        }
    }
}

// NanoKVM-Go input-router v1 (server/service/inputrouter/protocol.go).
struct Router {
    start: Instant,
    sequence: u32,
}

impl Router {
    fn send(
        &mut self,
        report: Report,
        send: impl FnOnce(&[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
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

#[cfg(test)]
mod tests {
    use super::*;

    fn feed(mut hid: Hid, records: &[[u8; 7]]) -> Vec<Vec<u8>> {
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
    fn legacy_masks_limit_reports_and_disconnect_cleanup() {
        let records = [CTRL, LEFT];
        assert!(feed(Hid::legacy(0), &records).is_empty());
        assert_eq!(
            feed(Hid::legacy(1), &records),
            [[1, 1, 0, 0, 0, 0, 0, 0, 0], [1, 0, 0, 0, 0, 0, 0, 0, 0]]
        );
        assert_eq!(
            feed(Hid::legacy(2), &records),
            [
                [2, 1, 0x1a, 0x09, 0xe6, 0x55, 0],
                [2, 0, 0x1a, 0x09, 0xe6, 0x55, 0],
            ]
        );
    }

    #[test]
    fn legacy_blur_releases_chord_and_drag_at_last_position_without_replaying_wheel() {
        let frames = feed(
            Hid::legacy(3),
            &[
                CTRL,
                [17, 0, 47, 0, 0, 0, 0],
                LEFT,
                [8, 0, 0, 255, 255, 0, 0],
                [3, 255, 255, 128, 0, 128, 0],
                BLUR,
                BLUR,
            ],
        );
        assert_eq!(frames.len(), 7);
        assert_eq!(frames[1], [1, 1, 0, 25, 0, 0, 0, 0, 0]);
        assert_eq!(frames[3], [2, 3, 0, 0, 255, 127, 0]);
        assert_eq!(frames[4], [2, 3, 255, 127, 0, 64, 127]);
        assert_eq!(frames[5], [1, 0, 0, 0, 0, 0, 0, 0, 0]);
        assert_eq!(frames[6], [2, 0, 255, 127, 0, 64, 0]);
    }

    #[test]
    fn legacy_does_not_release_after_button_up_scroll_or_hover() {
        let frames = feed(
            Hid::legacy(2),
            &[
                LEFT,
                [2, 0, 2, 0, 4, 0, 0],
                BLUR,
                [3, 0, 2, 0, 4, 127, 255],
                [3, 0, 2, 0, 4, 255, 254],
                BLUR,
                [0, 0, 4, 0, 2, 0, 0],
            ],
        );
        assert_eq!(frames.len(), 5);
        assert_eq!(frames[1], [2, 0, 1, 0, 2, 0, 0]);
        assert_eq!(frames[2], [2, 0, 1, 0, 2, 0, 129]);
        assert_eq!(frames[3], [2, 0, 1, 0, 2, 0, 2]);
        assert_eq!(frames[4], [2, 0, 2, 0, 1, 0, 0]);
    }

    #[test]
    fn blur_releases_chord_and_drag_once_without_a_coordinate_then_starts_clean() {
        let frames = feed(
            Hid::new(3),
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
        assert!(feed(Hid::new(0), &records).is_empty());
        let keyboard = feed(Hid::new(1), &records);
        assert_eq!(keyboard.len(), 2);
        assert_eq!(&keyboard[0][13..], &[1, 0, 0, 0, 0, 0, 0, 0]);
        assert_eq!(&keyboard[1][13..], &[0; 8]);
        let mouse = feed(Hid::new(2), &records);
        assert_eq!(mouse.len(), 2);
        assert_eq!(&mouse[0][13..], &[1, 0x34, 0x12, 0xcd, 0xab, 0, 0]);
        assert_eq!(&mouse[1][13..], &[2]);
    }

    #[test]
    fn drag_preserves_buttons_across_full_range_motion_and_signed_wheel() {
        let frames = feed(
            Hid::new(2),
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
            Hid::new(3),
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
