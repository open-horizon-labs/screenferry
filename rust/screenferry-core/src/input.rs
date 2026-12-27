//! Seven-byte SSH records from `host/receiver_input.hpp`, not SFI2 fleet input.

use std::io;

pub const KEYBOARD: u8 = 1;
pub const MOUSE: u8 = 2;

#[derive(Debug, PartialEq, Eq)]
pub enum Report {
    Keyboard([u8; 8]),
    Absolute {
        buttons: u8,
        x: u16,
        y: u16,
        wheel: i16,
    },
    ReleaseAbsolute,
}

pub struct State {
    mask: u8,
    keyboard: [u8; 8],
    // Some(0) still owns an absolute route after motion or button up.
    buttons: Option<u8>,
}

impl State {
    pub fn new(mask: u8) -> Self {
        Self {
            mask,
            keyboard: [0; 8],
            buttons: None,
        }
    }

    pub fn event(
        &mut self,
        record: [u8; 7],
        mut send: impl FnMut(Report) -> io::Result<()>,
    ) -> io::Result<()> {
        let [action, xh, xl, yh, yl, hi, lo] = record;
        let x = u16::from_be_bytes([xh, xl]);
        let y = u16::from_be_bytes([yh, yl]);
        let steps = i16::from_be_bytes([hi, lo]);
        if action == 4 {
            return self.release(send);
        }
        if matches!(action, 17 | 18) {
            // SSH carries Linux evdev in x, not a USB usage in the last word.
            if self.mask & KEYBOARD != 0 && y == 0 && steps == 0 {
                let mut next = self.keyboard;
                if change_key(&mut next, usage(x), action == 17) {
                    send(Report::Keyboard(next))?;
                    self.keyboard = next;
                }
            }
            return Ok(());
        }
        if self.mask & MOUSE == 0 {
            return Ok(());
        }
        let mut buttons = self.buttons.unwrap_or(0);
        let mut wheel = 0;
        match (action, steps) {
            (0, 0) => {}
            // SDL's up is negated on the SSH wire; HID up is positive.
            (3, n) if n != 0 => wheel = n.saturating_neg(),
            (1 | 2 | 8 | 9 | 19 | 20, 0) => {
                let bit = match action {
                    1 | 2 => 1,
                    8 | 9 => 2,
                    _ => 4,
                };
                let down = matches!(action, 1 | 8 | 19);
                if (buttons & bit != 0) == down {
                    return Ok(());
                }
                buttons ^= bit;
            }
            // No horizontal wheel on an absolute HID mouse. Don't move it either.
            _ => return Ok(()),
        }
        send(Report::Absolute {
            buttons,
            x,
            y,
            wheel,
        })?;
        self.buttons = Some(buttons);
        Ok(())
    }

    /// End this ownership episode without inventing a new pointer position.
    pub fn release(&mut self, mut send: impl FnMut(Report) -> io::Result<()>) -> io::Result<()> {
        if self.keyboard != [0; 8] {
            send(Report::Keyboard([0; 8]))?;
            self.keyboard = [0; 8];
        }
        if self.buttons.is_some() {
            send(Report::ReleaseAbsolute)?;
            self.buttons = None;
        }
        Ok(())
    }
}

fn change_key(report: &mut [u8; 8], usage: u8, down: bool) -> bool {
    if usage == 0 {
        return false;
    }
    if usage >= 0xe0 {
        let bit = 1 << (usage - 0xe0);
        if (report[0] & bit != 0) == down {
            return false;
        }
        report[0] ^= bit;
        return true;
    }
    let keys = &mut report[2..];
    if down {
        // Never evict a held key or queue a seventh press to fire later.
        if keys.contains(&usage) {
            return false;
        }
        let Some(slot) = keys.iter_mut().find(|key| **key == 0) else {
            return false;
        };
        *slot = usage;
    } else {
        let Some(index) = keys.iter().position(|&key| key == usage) else {
            return false;
        };
        keys.copy_within(index + 1.., index);
        keys[5] = 0;
    }
    true
}

// Inverse of receiver_input.hpp's evdev(): Linux key code -> USB keyboard
// page usage. Both SDL backslash keys arrive as KEY_BACKSLASH; use US '\'.
fn usage(code: u16) -> u8 {
    #[rustfmt::skip]
    const USAGES: [u8; 128] = [
        // +0   +1   +2   +3   +4   +5   +6   +7
           0,  41,  30,  31,  32,  33,  34,  35, //   0
          36,  37,  38,  39,  45,  46,  42,  43, //   8
          20,  26,   8,  21,  23,  28,  24,  12, //  16
          18,  19,  47,  48,  40, 224,   4,  22, //  24
           7,   9,  10,  11,  13,  14,  15,  51, //  32
          52,  53, 225,  49,  29,  27,   6,  25, //  40
           5,  17,  16,  54,  55,  56, 229,  85, //  48
         226,  44,  57,  58,  59,  60,  61,  62, //  56
          63,  64,  65,  66,  67,  83,  71,  95, //  64
          96,  97,  86,  92,  93,  94,  87,  89, //  72
          90,  91,  98,  99,   0,   0, 100,  68, //  80
          69,   0,   0,   0,   0,   0,   0,   0, //  88
          88, 228,  84,  70, 230,   0,  74,  82, //  96
          75,  80,  79,  77,  81,  78,  73,  76, // 104
           0,   0,   0,   0,   0, 103,   0,  72, // 112
           0, 133,   0,   0,   0, 227, 231, 101, // 120
    ];
    match code {
        0..=127 => USAGES[code as usize],
        139 => 118,                            // Menu
        183..=194 => 104 + (code - 183) as u8, // F13..F24
        _ => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rollover_and_repeats_do_not_lose_held_keys_or_replay_dropped_keys() {
        let mut state = State::new(KEYBOARD);
        let mut reports = Vec::new();
        let mut key = |action, code| {
            state
                .event([action, 0, code, 0, 0, 0, 0], |report| {
                    reports.push(report);
                    Ok(())
                })
                .unwrap();
        };
        for code in [30, 30, 48, 46, 32, 18, 33, 34, 54, 54] {
            key(17, code);
        }
        key(18, 34);
        key(18, 48);
        key(18, 54);
        assert_eq!(reports.len(), 9);
        assert_eq!(reports[6], Report::Keyboard([32, 0, 4, 5, 6, 7, 8, 9]));
        assert_eq!(reports[7], Report::Keyboard([32, 0, 4, 6, 7, 8, 9, 0]));
        assert_eq!(reports[8], Report::Keyboard([0, 0, 4, 6, 7, 8, 9, 0]));
    }

    #[test]
    fn failed_key_up_remains_releasable_at_disconnect() {
        let mut state = State::new(KEYBOARD);
        state.event([17, 0, 29, 0, 0, 0, 0], |_| Ok(())).unwrap();
        let error = state
            .event([18, 0, 29, 0, 0, 0, 0], |_| {
                Err(io::ErrorKind::BrokenPipe.into())
            })
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        let mut sent = None;
        state
            .release(|report| {
                sent = Some(report);
                Ok(())
            })
            .unwrap();
        assert_eq!(sent, Some(Report::Keyboard([0; 8])));
    }
}
