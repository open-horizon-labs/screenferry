//! UVC 1.1 EP0 requests. The composite gadget assigns interface numbers at bind.
use super::{INTERVAL, MAX_FRAME};

const PROBE: u8 = 1;
const COMMIT: u8 = 2;
const SET_CUR: u8 = 0x01;
const GET_CUR: u8 = 0x81;
const GET_MIN: u8 = 0x82;
const GET_MAX: u8 = 0x83;
const GET_RES: u8 = 0x84;
const GET_LEN: u8 = 0x85;
const GET_INFO: u8 = 0x86;
const GET_DEF: u8 = 0x87;
const CONTROL_LEN: u8 = 34;

// linux/usb/g_uvc.h: uvc_request_data, also the payload of UVC_EVENT_DATA.
#[repr(C)]
pub(super) struct Response {
    length: i32,
    bytes: [u8; 60],
}

impl Response {
    fn new(bytes: &[u8], requested: u16) -> Self {
        let mut response = Self {
            length: bytes.len().min(requested.into()) as i32,
            bytes: [0; 60],
        };
        response.bytes[..bytes.len()].copy_from_slice(bytes);
        response
    }
}

pub(super) struct Controls {
    control: u8,
    streaming: u8,
    max_packet: u32,
    packet: u32,
    pending: Option<(u8, u16)>,
    error: u8,
    pub committed: bool,
}

impl Controls {
    pub fn new(control: u8, streaming: u8, max_packet: u32) -> Self {
        Self {
            control,
            streaming,
            max_packet,
            packet: max_packet,
            pending: None,
            error: 0,
            committed: false,
        }
    }

    pub fn reset(&mut self, speed: u32) {
        *self = Self::new(self.control, self.streaming, self.max_packet);
        if speed == 2 {
            // USB_SPEED_FULL: f_uvc caps the isochronous endpoint at 1023.
            self.packet = self.max_packet.min(1023);
        }
    }

    fn mode(&self) -> [u8; 34] {
        let mut mode = [0; 34];
        mode[0] = 1; // fixed frame interval
        mode[2] = 1; // MJPEG
        mode[3] = 1; // 640x480
        mode[4..8].copy_from_slice(&INTERVAL.to_le_bytes());
        mode[18..22].copy_from_slice(&(MAX_FRAME as u32).to_le_bytes());
        mode[22..26].copy_from_slice(&self.packet.to_le_bytes());
        mode[26..30].copy_from_slice(&48_000_000u32.to_le_bytes());
        mode[30..].copy_from_slice(&[3, 1, 1, 1]); // FID + EOF, payload version 1
        mode
    }

    pub fn setup(&mut self, payload: &[u8; 64]) -> Response {
        let [kind, request, low, selector, interface, entity, lo, hi, ..] = *payload;
        let length = u16::from_le_bytes([lo, hi]);
        let reply = |bytes: &[u8]| Response::new(bytes, length);
        self.pending = None;
        let last_error = std::mem::take(&mut self.error);
        let stream = interface == self.streaming && entity == 0;
        if low == 0 && stream && matches!(selector, PROBE | COMMIT) {
            match (kind, request) {
                (0xa1, GET_CUR | GET_MIN | GET_MAX | GET_DEF) => return reply(&self.mode()),
                (0xa1, GET_RES) => return reply(&[0; 34]),
                (0xa1, GET_LEN) => return reply(&[CONTROL_LEN, 0]),
                (0xa1, GET_INFO) => return reply(&[3]), // GET and SET
                (0x21, SET_CUR) if matches!(length, 26 | 34) => {
                    self.pending = Some((selector, length));
                    return Response {
                        length: length.into(),
                        bytes: [0; 60],
                    };
                }
                _ => (),
            }
        } else if low == 0 && interface == self.control && kind == 0xa1 && selector == 2 {
            // 5.10's default camera terminal advertises AE mode, and processing
            // unit advertises brightness. Both are fixed on the remote encoder.
            match (entity, request) {
                (0, GET_CUR) => return reply(&[last_error]), // VC request error code
                (0..=2, GET_INFO) => return reply(&[1]),     // read only
                (1, GET_CUR | GET_DEF | GET_RES | GET_MIN | GET_MAX) => return reply(&[2]),
                (2, GET_CUR | GET_DEF | GET_MIN | GET_MAX) => return reply(&[0, 0]),
                (2, GET_RES) => return reply(&[1, 0]),
                _ => (),
            }
        }
        self.error = 6; // invalid control
        Response {
            length: -libc::EL2HLT, // stall EP0
            bytes: [0; 60],
        }
    }

    pub fn data(&mut self, payload: &[u8; 64]) {
        let Some((selector, expected)) = self.pending.take() else {
            return;
        };
        let length = i32::from_ne_bytes(payload[..4].try_into().unwrap());
        if length != i32::from(expected) {
            self.error = 7; // invalid request
            return;
        }
        // PROBE proposals (including zero indices) always resolve to the one
        // mode above. Never take a frame allocation or packet size from USB.
        if selector == COMMIT {
            self.committed = payload[6..8] == [1, 1];
            if !self.committed {
                self.error = 4; // out of range
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(kind: u8, op: u8, selector: u8, interface: u8, entity: u8, len: u8) -> [u8; 64] {
        let mut req = [0; 64];
        req[..8].copy_from_slice(&[kind, op, 0, selector, interface, entity, len, 0]);
        req
    }

    #[test]
    fn probe_clamps_untrusted_values_and_respects_host_length_and_speed() {
        let mut c = Controls::new(6, 7, 1024);
        let set = request(0x21, SET_CUR, PROBE, 7, 0, 26);
        assert_eq!(c.setup(&set).length, 26);
        let mut data = [0xff; 64];
        data[..4].copy_from_slice(&26i32.to_ne_bytes());
        c.data(&data);
        assert!(!c.committed);
        let get = request(0xa1, GET_CUR, PROBE, 7, 0, 26);
        let result = c.setup(&get);
        assert_eq!(result.length, 26);
        assert_eq!(&result.bytes[2..4], &[1, 1]);
        assert_eq!(&result.bytes[4..8], &666_666u32.to_le_bytes());
        assert_eq!(&result.bytes[18..26], &[0, 0, 8, 0, 0, 4, 0, 0]);
        c.reset(2);
        assert_eq!(&c.setup(&get).bytes[22..26], &1023u32.to_le_bytes());
        let len = c.setup(&request(0xa1, GET_LEN, COMMIT, 7, 0, 2));
        assert_eq!(&len.bytes[..2], &[34, 0]);
    }

    #[test]
    fn only_complete_matching_set_can_commit_and_disconnect_revokes_it() {
        let mut c = Controls::new(3, 4, 1024);
        let mut data = [0; 64];
        data[4..38].copy_from_slice(&c.mode());
        data[..4].copy_from_slice(&34i32.to_ne_bytes());
        let set = request(0x21, SET_CUR, COMMIT, 4, 0, 34);
        assert!(c.setup(&request(0x21, SET_CUR, COMMIT, 1, 0, 34)).length < 0);
        c.data(&data);
        assert!(!c.committed);
        c.setup(&set);
        c.data(&[0; 64]);
        c.data(&data);
        assert!(!c.committed);
        c.setup(&set);
        c.data(&data);
        assert!(c.committed);
        c.reset(3);
        assert!(!c.committed);
    }

    #[test]
    fn go_vendor_and_wrong_interface_requests_cannot_select_the_camera() {
        // Three HID and a duplex UAC2 function precede Go's VC and VS.
        let mut c = Controls::new(6, 7, 512);
        for speed in [2, 3, 5] {
            c.reset(speed);
            let mode = c.setup(&request(0xa1, GET_CUR, PROBE, 7, 0, 34));
            assert_eq!(&mode.bytes[22..26], &512u32.to_le_bytes());
        }
        let mut data = [0; 64];
        data[..4].copy_from_slice(&34i32.to_ne_bytes());
        data[4..38].copy_from_slice(&c.mode());
        for (kind, interface) in [(0x41, 6), (0x41, 7), (0x21, 6), (0x21, 1)] {
            assert!(
                c.setup(&request(kind, SET_CUR, COMMIT, interface, 0, 34))
                    .length
                    < 0
            );
            c.data(&data);
            assert!(!c.committed);
        }
        assert_eq!(
            c.setup(&request(0x21, SET_CUR, COMMIT, 7, 0, 34)).length,
            34
        );
        c.data(&data);
        assert!(c.committed);
    }

    #[test]
    fn vc_error_is_not_a_stream_commit_on_a_composite_gadget() {
        let mut c = Controls::new(3, 4, 1024);
        assert!(c.setup(&request(0x21, SET_CUR, COMMIT, 4, 0, 61)).length < 0);
        let error = request(0xa1, GET_CUR, 2, 3, 0, 1);
        assert_ne!(c.setup(&error).bytes[0], 0);
        assert_eq!(c.setup(&error).bytes[0], 0);
        assert_eq!(c.setup(&request(0xa1, GET_INFO, 2, 3, 2, 1)).bytes[0], 1);
    }
}
