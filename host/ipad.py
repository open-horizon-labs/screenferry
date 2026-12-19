"""USB-only iPad and Apple Vision Pro discovery and direct connections via the paired host's usbmuxd."""
import ctypes as C
import ctypes.util
import socket
import subprocess


class Device(C.Structure):
    _fields_ = [("handle", C.c_uint32), ("product_id", C.c_uint32),
                ("udid", C.c_char * 44), ("conn_type", C.c_int),
                ("conn_data", C.c_uint8 * 200)]


def attached():
    try:
        ids = subprocess.check_output(["idevice_id", "-l"], text=True, timeout=3, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = {}
    for udid in ids.split():
        try:
            def info(key):
                return subprocess.check_output(["ideviceinfo", "-s", "-u", udid, "-k", key],
                                               text=True, timeout=3).strip()
            if info("ProductType").startswith(("iPad", "RealityDevice")):
                rows["ipad:" + udid] = (info("DeviceName") or "iPad", "USB")
        except (OSError, subprocess.SubprocessError):
            continue
    return rows


def vision(serial):
    """Whether a USB-attached device is an Apple Vision Pro."""
    if serial.startswith("ipad:wifi:"):
        return False
    try:
        kind = subprocess.check_output(
            ["ideviceinfo", "-s", "-u", serial.removeprefix("ipad:"), "-k", "ProductType"],
            text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    return kind.startswith("RealityDevice")


def usb_serial(key):
    """The USB identifier of the paired device with this identity, while it is attached."""
    from devices import digest
    try:
        ids = subprocess.check_output(["idevice_id", "-l"], text=True, timeout=3, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return next(("ipad:" + udid for udid in ids.split() if digest("ipad:" + udid) == key), None)


def connect(serial, port=47832):
    if serial.startswith("ipad:wifi:"):
        from broker import runtime
        peer = socket.socket(socket.AF_UNIX)
        peer.settimeout(12)
        try:
            peer.connect(str(runtime() / ("wifi-" + serial.split(":")[2] + ".sock")))
        except OSError:
            peer.close()
            raise
        return peer
    lib = C.CDLL(ctypes.util.find_library("usbmuxd-2.0") or "libusbmuxd-2.0.so.7")
    lib.usbmuxd_get_device.argtypes = [C.c_char_p, C.POINTER(Device), C.c_int]
    lib.usbmuxd_connect.argtypes = [C.c_uint32, C.c_uint16]
    dev = Device()
    if lib.usbmuxd_get_device(serial.removeprefix("ipad:").encode(), C.byref(dev), 0) != 1:
        raise ConnectionError("iPad disconnected from USB")
    fd = lib.usbmuxd_connect(dev.handle, port)
    if fd < 0:
        raise ConnectionError("Open Screenferry on the unlocked iPad")
    peer = socket.socket(fileno=fd)
    peer.settimeout(2)
    return peer
