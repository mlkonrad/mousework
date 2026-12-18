"""HID++ 2.0 encoding for Logitech mice: reports, onboard profiles, buttons.

Pure encoding and decoding with no I/O; logitech.py does the talking. This
is not part of the SteelSeries clean-room specification. It was written from
the HID++ 2.0 feature descriptions Logitech has published and checked against
what a G305 (firmware RQM 78.00.B0004) actually reports: its feature table,
its read-only factory profile and the notifications it sends. No code from
Solaar or libratbag was used.
"""

from dataclasses import dataclass

from . import protocol as p

VENDOR_ID = 0x046D

REPORT_SHORT = 0x10  # 7 bytes: HID++ 1.0 receiver registers and notices
REPORT_LONG = 0x11  # 20 bytes: HID++ 2.0 requests and replies
LONG_LEN = 20
SHORT_LEN = 7
ERROR_20 = 0xFF  # HID++ 2.0 error reply: [0x11, dev, 0xFF, index, fn|swid, code]
ERROR_10 = 0x8F  # HID++ 1.0 error reply, also sent while the mouse is off

# The software id marks our requests; replies echo it and notifications carry 0.
SWID = 0x0D

# Feature ids
ROOT = 0x0000
FEATURE_SET = 0x0001
FIRMWARE_INFO = 0x0003
BATTERY_STATUS = 0x1000
ADJUSTABLE_DPI = 0x2201
REPORT_RATE = 0x8060
ONBOARD_PROFILES = 0x8100

# Receiver notice (HID++ 1.0) sent when a paired device links up or drops.
NOTICE_CONNECTION = 0x41
LINK_LOST_BIT = 0x40

# Error codes worth naming
ERR_INVALID_ARGUMENT = 0x02

# Onboard profiles (0x8100) functions
OB_GET_DESCRIPTION = 0
OB_SET_MODE = 1
OB_GET_MODE = 2
OB_SET_CURRENT_PROFILE = 3
OB_GET_CURRENT_PROFILE = 4
OB_MEMORY_READ = 5
OB_WRITE_START = 6
OB_WRITE = 7
OB_WRITE_END = 8
OB_GET_DPI_INDEX = 0xB
OB_SET_DPI_INDEX = 0xC
OB_EVENT_DPI_INDEX = 1  # notification: params[0] is the new DPI index

MODE_ONBOARD = 1
MODE_HOST = 2

DIRECTORY_SECTOR = 0x0000  # user profile directory, in writable flash
USER_PROFILE_SECTOR = 0x0001
ROM_DIRECTORY_SECTOR = 0x0100  # factory directory, read-only
READ_CHUNK = 16


def request(index, function, *params):
    """A long HID++ 2.0 request for the device behind this hidraw node.

    The device index byte is 0xFF: hid-logitech-dj replaces it with the
    paired slot of the device whose node the report is written to.
    """
    payload = bytes([REPORT_LONG, 0xFF, index, (function << 4) | SWID, *params])
    if len(payload) > LONG_LEN:
        raise ValueError("request longer than one report")
    return payload.ljust(LONG_LEN, b"\0")


def register_read(register, sub):
    """A short HID++ 1.0 read of a receiver register (device index 0xFF)."""
    return bytes([REPORT_SHORT, 0xFF, 0x81, register, sub, 0, 0])


class Hidpp20Error(Exception):
    def __init__(self, code):
        super().__init__(f"HID++ error {code}")
        self.code = code


def match_reply(report, index, function):
    """The parameters of a reply to (index, function), or None if it isn't one.

    Raises Hidpp20Error for an error reply to it, and returns False for the
    HID++ 1.0 error the receiver sends when the device isn't reachable.
    """
    if len(report) < 7 or report[0] not in (REPORT_SHORT, REPORT_LONG):
        return None
    fn = (function << 4) | SWID
    if report[2] == ERROR_20 and report[3] == index and report[4] == fn:
        raise Hidpp20Error(report[5])
    if report[2] == ERROR_10 and report[3] == index and report[4] == fn:
        return False
    if report[0] == REPORT_LONG and report[2] == index and report[3] == fn:
        return report[4:]
    return None


def crc16(data):
    """CRC-CCITT (polynomial 0x1021, start 0xFFFF) that ends each flash sector."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def seal(sector):
    """The sector with its CRC (big-endian) in the last two bytes."""
    body = bytes(sector[:-2])
    return body + crc16(body).to_bytes(2, "big")


def sealed(sector):
    """True if the sector ends in a valid CRC."""
    return len(sector) > 2 and crc16(sector[:-2]) == int.from_bytes(sector[-2:], "big")


@dataclass(frozen=True)
class OnboardDescription:
    profile_format: int
    profile_count: int
    button_count: int
    sector_size: int


def decode_description(r):
    """0x8100 getDescription: memory model, formats, counts, sector size."""
    return OnboardDescription(profile_format=r[1], profile_count=r[3], button_count=r[5],
                              sector_size=int.from_bytes(r[7:9], "big"))


def decode_firmware(r):
    """0x0003 getFwInfo for one entity: 'RQM 78.00.B0004'.

    Returns (entity type, text); type 0 is the main application.
    """
    name = bytes(r[1:4]).decode("ascii", "replace").strip("\0 ")
    return r[0], f"{name} {r[4]:02x}.{r[5]:02x}.B{int.from_bytes(r[6:8], 'big'):04X}"


def decode_receiver_version(major_minor, build):
    """Receiver registers 0xF1/01 and 0xF1/02, formatted like decode_firmware."""
    return f"{major_minor[0]:02x}.{major_minor[1]:02x}.B{int.from_bytes(build[:2], 'big'):04X}"


# 0x1000 battery status: 0 discharging, 1 recharging, 2 almost full, 3 full,
# 4 slow recharge, 5 invalid battery, 6 thermal error.
_BATTERY_STATES = {0: 0, 1: 1, 2: 1, 3: 2, 4: 1}


def decode_battery(r):
    """0x1000 getBatteryLevelStatus (and its event): level %, next level, status."""
    level = r[0] if 1 <= r[0] <= 100 else p.BATTERY_UNKNOWN
    return p.Battery(level, _BATTERY_STATES.get(r[2], 0))


def decode_report_rate(r):
    """0x8060 getReportRate: milliseconds -> Hz."""
    return 1000 // r[0] if r[0] else None


# --- Onboard profile sector, format 3 ---
#
# Checked against the G305's factory profile (ROM sector 0x0101):
#   0       report interval in ms
#   1       DPI index used at power-up
#   2       DPI index while a "DPI shift" button is held
#   3..12   five DPI values, u16 little-endian, 0 = unused
#   32..    four bytes per button: 80 01 00 mask = mouse button,
#           80 02 mods key = keyboard, 80 03 usage(be16) = consumer key,
#           90 05 00 00 = cycle DPI presets
#   last 2  CRC
# Everything else (lighting, name, power fields) is kept as read.

OFFSET_RATE = 0
OFFSET_DEFAULT_DPI = 1
OFFSET_SHIFT_DPI = 2
OFFSET_DPI = 3
OFFSET_BUTTONS = 32
DPI_SLOTS = 5

TYPE_HID = 0x80
HID_MOUSE = 0x01
HID_KEYBOARD = 0x02
HID_CONSUMER = 0x03
TYPE_SPECIAL = 0x90
SPECIAL_DPI_CYCLE = 0x05


class Profile:
    """A mutable copy of one onboard profile sector."""

    def __init__(self, data, button_count):
        self.data = bytearray(data)
        self.button_count = button_count

    def __bytes__(self):
        return bytes(self.data)

    @property
    def report_ms(self):
        return self.data[OFFSET_RATE]

    @report_ms.setter
    def report_ms(self, ms):
        self.data[OFFSET_RATE] = ms

    @property
    def dpi(self):
        """The DPI values in slot order, unused slots left out."""
        values = [int.from_bytes(self.data[OFFSET_DPI + 2 * i:OFFSET_DPI + 2 * i + 2], "little")
                  for i in range(DPI_SLOTS)]
        return [v for v in values if v not in (0, 0xFFFF)]

    def set_dpi(self, values, default_index):
        if not 1 <= len(values) <= DPI_SLOTS:
            raise ValueError(f"need 1..{DPI_SLOTS} DPI values")
        slots = list(values) + [0] * (DPI_SLOTS - len(values))
        for i, value in enumerate(slots):
            self.data[OFFSET_DPI + 2 * i:OFFSET_DPI + 2 * i + 2] = value.to_bytes(2, "little")
        self.data[OFFSET_DEFAULT_DPI] = default_index
        if self.data[OFFSET_SHIFT_DPI] >= len(values):
            self.data[OFFSET_SHIFT_DPI] = 0

    @property
    def default_dpi_index(self):
        return self.data[OFFSET_DEFAULT_DPI]

    def button(self, slot):
        start = OFFSET_BUTTONS + 4 * slot
        return bytes(self.data[start:start + 4])

    def set_button(self, slot, encoded):
        if not 0 <= slot < self.button_count:
            raise ValueError(f"button slot {slot} out of range")
        start = OFFSET_BUTTONS + 4 * slot
        self.data[start:start + 4] = encoded


# Mousework's action names (protocol.BUTTON_NAMES) in G305 slot order.
BUTTON_SLOTS = ("left", "right", "middle", "back", "forward", "cpi")

_MODIFIER_BITS = {usage: 1 << (usage - 0xE0) for usage in range(0xE0, 0xE8)}


def encode_button(binding):
    """protocol.Binding -> the four bytes of an onboard profile button."""
    fn = binding.function
    if fn == p.FN_DISABLED:
        return bytes([TYPE_HID, HID_MOUSE, 0, 0])  # a mouse button with no buttons
    if 1 <= fn <= 6:  # protocol.MOUSE_BUTTON_ACTIONS: left..button6
        return bytes([TYPE_HID, HID_MOUSE, *(1 << (fn - 1)).to_bytes(2, "big")])
    if fn == p.FN_CPI_CYCLE:
        return bytes([TYPE_SPECIAL, SPECIAL_DPI_CYCLE, 0, 0])
    if fn == p.FN_MEDIA:
        return bytes([TYPE_HID, HID_CONSUMER, *binding.keys[0].to_bytes(2, "big")])
    if fn == p.FN_KEYBOARD:
        mods = sum(_MODIFIER_BITS.get(u, 0) for u in binding.keys)
        keys = [u for u in binding.keys if u and u not in _MODIFIER_BITS]
        return bytes([TYPE_HID, HID_KEYBOARD, mods, keys[0] if keys else 0])
    raise ValueError(f"this mouse can't bind {p.format_action(binding)!r} to a button")


def decode_button(raw):
    """The four bytes of a button -> protocol.Binding, or None if unknown."""
    kind, sub = raw[0], raw[1]
    value = int.from_bytes(raw[2:4], "big")
    if kind == TYPE_HID and sub == HID_MOUSE:
        if value == 0:
            return p.DISABLED
        if value & (value - 1) == 0 and value < 0x40:
            return p.Binding(value.bit_length())
    if kind == TYPE_HID and sub == HID_CONSUMER:
        return p.Binding(p.FN_MEDIA, (value, 0, 0, 0))
    if kind == TYPE_HID and sub == HID_KEYBOARD:
        mods = [u for u, bit in _MODIFIER_BITS.items() if raw[2] & bit]
        usages = mods + ([raw[3]] if raw[3] else [])
        return p.Binding(p.FN_KEYBOARD, tuple(usages + [0] * (4 - len(usages)))[:4])
    if kind == TYPE_SPECIAL and sub == SPECIAL_DPI_CYCLE:
        return p.Binding(p.FN_CPI_CYCLE)
    return None


def directory(rom_directory, sector_size):
    """A user directory listing USER_PROFILE_SECTOR, sealed.

    The entry copies the factory directory's first entry, flags included,
    with the sector number replaced.
    """
    entry = bytes([USER_PROFILE_SECTOR >> 8, USER_PROFILE_SECTOR & 0xFF, *rom_directory[2:4]])
    data = entry + b"\xff\xff"
    return seal(data.ljust(sector_size, b"\xff"))
