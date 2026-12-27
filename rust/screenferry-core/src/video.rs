//! Forward the stock encoder's Annex B access units to `screenferry-view --dynamic`.

use std::collections::BTreeMap;
use std::io::{self, Write};

const MAX_PACKET: usize = 8 * 1024 * 1024;
const START: &[u8] = &[0, 0, 0, 1];

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

struct Parameter<T> {
    nal: Vec<u8>,
    value: T,
}

// IDs are bounded by H.264 (32 SPS, 256 PPS). Never retain a capture buffer.
fn remember<T>(sets: &mut BTreeMap<u8, Parameter<T>>, id: u8, nal: &[u8], value: T) -> bool {
    if sets.get(&id).is_some_and(|old| old.nal == nal) {
        return false;
    }
    sets.insert(
        id,
        Parameter {
            nal: nal.to_vec(),
            value,
        },
    );
    true
}

pub struct Video<W: Write> {
    writer: W,
    sequences: BTreeMap<u8, Parameter<[u16; 2]>>,
    pictures: BTreeMap<u8, Parameter<u8>>,
    active_pps: Option<u8>,
    sent_header: bool,
}

impl<W: Write> Video<W> {
    pub fn new(writer: W) -> Self {
        Self {
            writer,
            sequences: BTreeMap::new(),
            pictures: BTreeMap::new(),
            active_pps: None,
            sent_header: false,
        }
    }

    /// One complete access unit or a message containing only prefix NALs.
    /// A vendor keyframe flag can mean just SPS/PPS; only an IDR starts a GOP.
    pub fn push(&mut self, pts_us: u64, annex_b: &[u8]) -> io::Result<bool> {
        if annex_b.is_empty() || annex_b.len() > MAX_PACKET {
            return Err(invalid("invalid H.264 access unit length"));
        }
        let mut rest = annex_b;
        let mut inline_sps = [false; 32];
        let mut inline_pps = [false; 256];
        let mut insert_at = 0;
        let mut slice = None;
        while !rest.is_empty() {
            let nal = take_nal(&mut rest)?;
            let kind = nal[0] & 31;
            if nal[0] & 0x80 != 0 || (matches!(kind, 5 | 7 | 8) && nal[0] & 0x60 == 0) {
                return Err(invalid("invalid H.264 NAL header"));
            }
            let mut bits = Bits::new(&nal[1..]);
            match kind {
                7 | 8 => {
                    if slice.is_some() || nal.len() > 4096 {
                        return Err(invalid("misplaced or oversized H.264 parameter set"));
                    }
                    let changed = if kind == 7 {
                        let (id, size) = sequence(bits)?;
                        inline_sps[id as usize] = true;
                        insert_at = annex_b.len() - rest.len();
                        remember(&mut self.sequences, id, nal, size)
                    } else {
                        let id = bits.ue(255)? as u8;
                        let sps = bits.ue(31)? as u8;
                        bits.read(2)?; // entropy coding and bottom-field flags
                        inline_pps[id as usize] = true;
                        remember(&mut self.pictures, id, nal, sps)
                    };
                    if changed {
                        self.active_pps = None;
                    }
                }
                1 | 5 => {
                    let first = bits.ue(65535)? == 0;
                    let slice_type = bits.ue(9)? % 5;
                    let pps = bits.ue(255)? as u8;
                    bits.read(4)?; // minimum frame_num width
                    let idr = kind == 5;
                    if first != slice.is_none()
                        || (idr && !matches!(slice_type, 2 | 4))
                        || slice.is_some_and(|s| s != (idr, pps))
                    {
                        return Err(invalid("inconsistent H.264 slices"));
                    }
                    slice = Some((idr, pps));
                }
                9 if slice.is_none() => insert_at = annex_b.len() - rest.len(), // AUD
                6 | 10..=12 => {} // SEI, end markers, filler
                _ => return Err(invalid("unsupported H.264 NAL unit")),
            }
        }

        let Some((idr, id)) = slice else {
            return Ok(false);
        };
        let switching = self.active_pps != Some(id);
        if switching {
            self.active_pps = None;
            if !idr {
                return Ok(false);
            }
        }
        let Some(pps) = self.pictures.get(&id) else {
            return Ok(false);
        };
        let Some(sps) = self.sequences.get(&pps.value) else {
            return Ok(false);
        };

        // Supply only missing sets, after any AUD and before the first slice.
        // Keep the picture borrowed, including large IDRs, throughout the write.
        let extra = [
            (switching && !inline_sps[pps.value as usize]).then_some(&sps.nal),
            (switching && !inline_pps[id as usize]).then_some(&pps.nal),
        ];
        let size = annex_b.len()
            + extra
                .iter()
                .flatten()
                .map(|n| START.len() + n.len())
                .sum::<usize>();
        if size > MAX_PACKET {
            return Err(invalid(
                "H.264 packet with parameter sets exceeds receiver limit",
            ));
        }
        if !self.sent_header {
            let [w, h] = sps.value;
            let mut header = [0u8; 12];
            header[..2].copy_from_slice(&w.to_be_bytes());
            header[2..4].copy_from_slice(&h.to_be_bytes());
            header[4..8].copy_from_slice(&1f32.to_be_bytes());
            header[8..].copy_from_slice(&1f32.to_be_bytes());
            self.writer.write_all(&header)?;
            self.sent_header = true;
        }
        let mut packet = [0u8; 12];
        packet[..4].copy_from_slice(&(size as u32).to_be_bytes());
        packet[4..].copy_from_slice(&pts_us.to_be_bytes());
        self.writer.write_all(&packet)?;
        if size != annex_b.len() {
            self.writer.write_all(&annex_b[..insert_at])?;
            for nal in extra.into_iter().flatten() {
                self.writer.write_all(START)?;
                self.writer.write_all(nal)?;
            }
            self.writer.write_all(&annex_b[insert_at..])?;
        } else {
            self.writer.write_all(annex_b)?;
        }
        self.writer.flush()?;
        self.active_pps = Some(id);
        Ok(true)
    }
}

// Accept three- and four-byte start codes and Annex B leading/trailing zeros.
fn take_nal<'a>(input: &mut &'a [u8]) -> io::Result<&'a [u8]> {
    let zeros = input.iter().take_while(|&&b| b == 0).count();
    if zeros < 2 || input.get(zeros) != Some(&1) {
        return Err(invalid("missing Annex B start code"));
    }
    let data = &input[zeros + 1..];
    let mut end = data
        .windows(3)
        .position(|w| w == [0, 0, 1])
        .unwrap_or(data.len());
    while end > 0 && data[end - 1] == 0 {
        end -= 1;
    }
    if end < 2 {
        return Err(invalid("empty or truncated H.264 NAL unit"));
    }
    *input = if data[end..].iter().all(|&b| b == 0) {
        &[]
    } else {
        &data[end..]
    };
    Ok(&data[..end])
}

// Read only the RBSP fields needed for framing; don't unescape entire slices.
struct Bits<'a> {
    bytes: &'a [u8],
    zeros: u8,
    left: u8,
    byte: u8,
}

impl<'a> Bits<'a> {
    fn new(bytes: &'a [u8]) -> Self {
        Self {
            bytes,
            zeros: 0,
            left: 0,
            byte: 0,
        }
    }

    fn bit(&mut self) -> io::Result<bool> {
        if self.left == 0 {
            if self.zeros == 2 && self.bytes.first() == Some(&3) {
                self.bytes = &self.bytes[1..];
                if !matches!(self.bytes.first(), Some(0..=3)) {
                    return Err(invalid("invalid H.264 emulation prevention byte"));
                }
                self.zeros = 0;
            }
            let Some((&byte, rest)) = self.bytes.split_first() else {
                return Err(invalid("truncated H.264 header"));
            };
            self.bytes = rest;
            self.zeros = if byte == 0 { self.zeros + 1 } else { 0 };
            self.byte = byte;
            self.left = 8;
        }
        self.left -= 1;
        Ok(self.byte & (1 << self.left) != 0)
    }

    fn read(&mut self, count: u32) -> io::Result<u32> {
        let mut n = 0;
        for _ in 0..count {
            n = (n << 1) | u32::from(self.bit()?);
        }
        Ok(n)
    }

    fn ue(&mut self, max: u32) -> io::Result<u32> {
        let mut zeros = 0;
        while !self.bit()? {
            zeros += 1;
            if zeros > 31 {
                return Err(invalid("oversized H.264 Exp-Golomb code"));
            }
        }
        let value = ((1u32 << zeros) - 1) + self.read(zeros)?;
        if value > max {
            return Err(invalid("H.264 field out of range"));
        }
        Ok(value)
    }

    fn scaling_list(&mut self, count: usize) -> io::Result<()> {
        let mut scale = 8;
        for _ in 0..count {
            let n = self.ue(256)? as i32;
            let delta = if n % 2 == 0 { -n / 2 } else { (n + 1) / 2 };
            scale = (scale + delta) & 255;
            if scale == 0 {
                break;
            }
        }
        Ok(())
    }
}

// H.264 §7.3.2.1.1 and §7.4.2.1.1: coded macroblocks, field pictures, and
// chroma-dependent crop units. Apply receiver.cpp's decoder limits before crop.
fn sequence(mut b: Bits<'_>) -> io::Result<(u8, [u16; 2])> {
    let profile = b.read(8)?;
    b.read(16)?; // constraint flags, level_idc
    let id = b.ue(31)? as u8;
    let chroma = match profile {
        66 | 77 | 88 => 1,
        44 | 83 | 86 | 100 | 110 | 118 | 122 | 128 | 134 | 135 | 138 | 139 | 144 | 244 => {
            let format = b.ue(3)?;
            let separate = format == 3 && b.bit()?;
            b.ue(6)?; // bit_depth_luma_minus8
            b.ue(6)?; // bit_depth_chroma_minus8
            b.bit()?; // qpprime_y_zero_transform_bypass_flag
            if b.bit()? {
                for i in 0..if format == 3 { 12 } else { 8 } {
                    if b.bit()? {
                        b.scaling_list(if i < 6 { 16 } else { 64 })?;
                    }
                }
            }
            if separate { 0 } else { format }
        }
        _ => return Err(invalid("unsupported H.264 profile")),
    };
    b.ue(12)?; // log2_max_frame_num_minus4
    match b.ue(2)? {
        0 => {
            b.ue(12)?;
        }
        1 => {
            b.bit()?;
            b.ue(u32::MAX)?; // signed offsets have the same code lengths
            b.ue(u32::MAX)?;
            for _ in 0..b.ue(255)? {
                b.ue(u32::MAX)?;
            }
        }
        _ => {}
    }
    b.ue(16)?; // max_num_ref_frames
    b.bit()?; // gaps_in_frame_num_value_allowed_flag
    let width = 16 * (b.ue(511)? + 1);
    let map_height = 16 * (b.ue(511)? + 1);
    let fields = if b.bit()? {
        1
    } else {
        b.bit()?;
        2
    };
    let height = fields * map_height;
    if height > 8192 || width * height > 16 * 1024 * 1024 {
        return Err(invalid("H.264 picture exceeds receiver limits"));
    }
    b.bit()?; // direct_8x8_inference_flag
    let (mut x, mut y) = (0, 0);
    if b.bit()? {
        let unit_x = if matches!(chroma, 1 | 2) { 2 } else { 1 };
        let unit_y = fields * if chroma == 1 { 2 } else { 1 };
        x = unit_x * (b.ue(width)? + b.ue(width)?);
        y = unit_y * (b.ue(height)? + b.ue(height)?);
    }
    b.read(2)?; // VUI presence and at least one VUI or RBSP trailing bit
    if x >= width || y >= height {
        return Err(invalid("invalid H.264 crop"));
    }
    Ok((id, [(width - x) as u16, (height - y) as u16]))
}

#[cfg(test)]
mod tests {
    use super::*;

    // Black 16x16 and 32x18 frames: ffmpeg -f lavfi -i color=s=16x16:r=25
    // -frames:v 2 -c:v libx264 -threads 1 -bf 0 -bsf:v filter_units=remove_types=6 -f h264 -
    const SPS: &[u8] = b"\0\0\0\x01\x67\x64\x00\x0a\xac\xb2\x3d\x80\x88\x00\x00\x03\x00\x08\x00\x00\x03\x01\x90\x78\x91\x32\x40";
    const PPS: &[u8] = b"\0\0\0\x01\x68\xeb\xc3\xcb\x22\xc0";
    const IDR: &[u8] = b"\0\0\x01\x65\x88\x84\x0b\xff\xfe\xf6\xae\xfc\xcb\x2b\x74\x7f\x81";
    const P: &[u8] = b"\0\0\0\x01\x41\x9a\x3b\x10\xaf\xfe\xc0";
    const SPS_32: &[u8] = b"\0\0\0\x01\x67\x64\x00\x0a\xac\xb2\x12\xfc\x46\x02\x20\x00\x00\x03\x00\x20\x00\x00\x06\x41\xe2\x44\xc9";
    const IDR_32: &[u8] =
        b"\0\0\x01\x65\x88\x84\x0b\xff\xfe\xf6\xae\xfc\xcb\x2b\x74\x7e\x95\x2c\xd5\x85\x4f\x81";

    #[test]
    fn fragmented_parameters_wait_for_idr_and_preserve_picture_pts() -> io::Result<()> {
        let mut video = Video::new(Vec::new());
        for nal in [P, SPS, IDR, PPS, P] {
            assert!(!video.push(0, nal)?);
        }
        assert!(video.writer.is_empty());
        assert!(video.push(0x0102030405060708, IDR)?);
        assert!(video.push(42, P)?);
        let bytes = video.writer;
        assert_eq!(bytes[..12], [0, 16, 0, 16, 63, 128, 0, 0, 63, 128, 0, 0]);
        assert_eq!(bytes[12..24], [0, 0, 0, 54, 1, 2, 3, 4, 5, 6, 7, 8]);
        assert_eq!(bytes[24..78], [SPS, PPS, IDR].concat());
        assert_eq!(bytes[78..90], [0, 0, 0, 11, 0, 0, 0, 0, 0, 0, 0, 42]);
        assert_eq!(&bytes[90..], P);
        Ok(())
    }

    #[test]
    fn mode_change_needs_idr_but_no_second_ssh_header() -> io::Result<()> {
        let mut video = Video::new(Vec::new());
        let first = [SPS, PPS, IDR].concat();
        assert!(video.push(1, &first)?);
        assert_eq!(&video.writer[24..], first);
        assert!(!video.push(2, SPS)?);
        assert!(video.push(3, P)?);
        let start = video.writer.len();
        assert!(!video.push(4, SPS_32)?);
        assert!(!video.push(5, P)?);
        let aud: &[u8] = &[0, 0, 0, 1, 9, 0x10];
        assert!(video.push(6, &[aud, PPS, IDR_32].concat())?);
        let next = [aud, SPS_32, PPS, IDR_32].concat();
        assert_eq!(
            video.writer[start..start + 4],
            (next.len() as u32).to_be_bytes()
        );
        assert_eq!(video.writer[start + 4..start + 12], 6u64.to_be_bytes());
        assert_eq!(&video.writer[start + 12..], next);
        Ok(())
    }

    #[test]
    fn header_uses_the_sets_referenced_by_the_slice() -> io::Result<()> {
        // Baseline 48x32, -x264-params sps-id=2.
        let sps: &[u8] = b"\0\0\0\x01\x67\x42\xc0\x0a\x76\x43\x5b\xff\x00\x02\x00\x03\x10\x00\x00\x03\x00\x10\x00\x00\x03\x03\x20\xf1\x22\x64\x80";
        let pps: &[u8] = b"\0\0\0\x01\x68\x6c\xb8\x3c\xb2";
        let idr: &[u8] = b"\0\0\x01\x65\x88\x61\x02\xbc\x98\xa0\x00\x29\xef\x27\x27\x5d\x75\xe0";
        let mut video = Video::new(Vec::new());
        for nal in [SPS, PPS, idr, pps, idr, sps, SPS] {
            assert!(!video.push(0, nal)?);
        }
        assert!(video.push(1, idr)?);
        assert_eq!(video.writer[..4], [0, 48, 0, 32]);
        assert_eq!(video.writer[24..], [sps, pps, idr].concat());
        Ok(())
    }

    #[test]
    fn crop_units_follow_chroma_and_field_mode() -> io::Result<()> {
        let hd = b"\x64\x00\x28\xac\xb2\x00\xf0\x04\x4f\xcb\x80\x88\x00\x00\x03\x00\x08\x00\x00\x03\x01\x90\x78\xc1\x92\x40";
        let interlaced = b"\x64\x00\x1e\xac\xe4\x02\xd1\xed\xff\x80\x01\x00\x01\x88\x00\x00\x03\x00\x08\x00\x00\x03\x01\x90\xf8\xa1\x52\x40";
        let full_chroma = b"\xf4\x00\x0a\x91\x96\x43\x7e\x49\x30\x11\x00\x00\x03\x00\x01\x00\x00\x03\x00\x32\x0f\x12\x26\x48";
        assert_eq!(sequence(Bits::new(hd))?.1, [1920, 1080]);
        assert_eq!(sequence(Bits::new(interlaced))?.1, [720, 480]);
        assert_eq!(sequence(Bits::new(full_chroma))?.1, [45, 45]);
        Ok(())
    }

    #[test]
    fn bad_framing_and_oversized_combined_packet_emit_nothing() -> io::Result<()> {
        let mut video = Video::new(Vec::new());
        for bad in [
            &[][..],
            &SPS[4..],
            &SPS[..10],
            b"\0\0\x01",
            b"\0\0\x01\xe5\xff",
            &IDR[..5],
        ] {
            assert_eq!(
                video.push(0, bad).unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
        assert!(!video.push(1, &[SPS, PPS].concat())?);
        let mut big = IDR.to_vec();
        big.resize(MAX_PACKET, 0xff);
        assert_eq!(
            video.push(2, &big).unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        assert!(video.writer.is_empty());
        Ok(())
    }
}
