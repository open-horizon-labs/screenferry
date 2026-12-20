"""
HID Report Descriptor: combo keyboard (Report ID 1) + mouse (Report ID 2).

Keyboard report (9 bytes incl. report ID):
    [0x01, modifier, reserved, key0..key5]

Mouse report (6 bytes incl. report ID):
    [0x02, buttons, dx, dy, wheel, pan]   (signed deltas)

Adapted from sakethwithanh/iconnect (see iconnect-LICENSE).
"""

REPORT_DESCRIPTOR = bytes([
    # --- Keyboard collection (Report ID 1) ---
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x06,        # Usage (Keyboard)
    0xa1, 0x01,        # Collection (Application)
    0x85, 0x01,        #   Report ID (1)
    0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
    0x19, 0xe0,        #   Usage Min (LeftCtrl)
    0x29, 0xe7,        #   Usage Max (RightGUI)
    0x15, 0x00, 0x25, 0x01,
    0x75, 0x01, 0x95, 0x08,
    0x81, 0x02,        #   Input — 8 modifier bits
    0x95, 0x01, 0x75, 0x08,
    0x81, 0x01,        #   Input — reserved byte
    0x95, 0x06, 0x75, 0x08,
    0x15, 0x00, 0x25, 0x65,
    0x05, 0x07,
    0x19, 0x00, 0x29, 0x65,
    0x81, 0x00,        #   Input — 6 key array
    0xc0,              # End Collection

    # --- Mouse collection (Report ID 2) ---
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x02,        # Usage (Mouse)
    0xa1, 0x01,        # Collection (Application)
    0x85, 0x02,        #   Report ID (2)
    0x09, 0x01,        #   Usage (Pointer)
    0xa1, 0x00,        #   Collection (Physical)
    0x05, 0x09,        #     Usage Page (Buttons)
    0x19, 0x01, 0x29, 0x03,
    0x15, 0x00, 0x25, 0x01,
    0x95, 0x03, 0x75, 0x01,
    0x81, 0x02,        #     3 button bits
    0x95, 0x01, 0x75, 0x05,
    0x81, 0x01,        #     padding
    0x05, 0x01,
    0x09, 0x30,        #     X
    0x09, 0x31,        #     Y
    0x09, 0x38,        #     Wheel
    0x15, 0x81, 0x25, 0x7f,
    0x75, 0x08, 0x95, 0x03,
    0x81, 0x06,        #     3 signed bytes, relative
    0x05, 0x0c,        #     Consumer
    0x0a, 0x38, 0x02,  #     AC Pan (horizontal scroll)
    0x95, 0x01, 0x81, 0x06,
    0xc0,              #   End Collection
    0xc0,              # End Collection
])


def keyboard(key=0):
    return bytes([0xa1, 1, 0, 0, key, 0, 0, 0, 0, 0])


def mouse(dx=0, dy=0, wheel=0):
    return b"\xa1\x02\x00" + bytes((dx & 255, dy & 255, wheel & 255, 0))


def reports(action):
    if action == "type":
        for char in "screenferry":
            yield keyboard(4 + ord(char) - ord("a"))
            yield keyboard()
    elif action == "move":
        for _ in range(2):
            for dx in (4, -4):
                for _ in range(32):
                    yield mouse(dx)
        yield mouse()
    elif action == "scroll":
        for step in (1, -1):
            for _ in range(4):
                yield mouse(wheel=step)
        yield mouse()
    else:
        raise ValueError(action)


def control_reply(packet):
    """HIDP report protocol only; the SDP record does not advertise boot mode."""
    if packet == b"\x60":  # GET_PROTOCOL
        return b"\xa0\x01"
    if packet == b"\x71":  # SET_PROTOCOL(report)
        return b"\x00"
    if packet[0] in (0x41, 0x49) and len(packet) >= 2:  # GET_REPORT(input)
        if packet[1] not in (1, 2):
            return b"\x02"
        report = keyboard() if packet[1] == 1 else mouse()
        if packet[0] == 0x49:
            if len(packet) != 4:
                return b"\x04"
            return report[:1 + int.from_bytes(packet[2:], "little")]
        return report
    if packet[0] >> 4 not in (0, 1, 10):
        return b"\x03"  # unsupported
