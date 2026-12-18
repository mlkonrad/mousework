"""Logitech mice over HID++ 2.0, with the same interface as device.Mouse.

Settings live in the mouse's onboard profile (feature 0x8100): Mousework keeps
one user profile in flash sector 0x0001, starting from the factory profile the
first time. Each write compares the new sector with the one in flash and
writes only when they differ, so reconnects and re-applied profiles don't wear
the flash. A sector that fails its CRC is ignored by the mouse, which then
runs its read-only factory profile again; nothing here can make it unusable.
"""

import contextlib
import fcntl
import glob
import os
import select
import threading
import time

from . import device, hidpp, models
from . import protocol as p

QUERY_TIMEOUT_S = 1.0
REPORT_READ_LEN = 64


def find():
    """(model, node, receiver node or None) for the first supported Logitech mouse.

    Looks for the hidraw node hid-logitech-dj creates for the mouse itself,
    so it doesn't matter which receiver it is paired with.
    """
    for model in models.LOGITECH_MODELS:
        wanted = f"HID_ID=0003:{model.vendor_id:08X}:{model.product_id:08X}"
        for sys_path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                with open(os.path.join(sys_path, "device/uevent")) as f:
                    if wanted not in f.read().upper():
                        continue
            except OSError:
                continue
            return model, "/dev/" + os.path.basename(sys_path), _receiver_node(sys_path)
    return None


def _receiver_node(mouse_sys_path):
    """The receiver's hidraw node: the mouse's HID device sits under the receiver's."""
    receiver = os.path.dirname(os.path.realpath(os.path.join(mouse_sys_path, "device")))
    nodes = sorted(glob.glob(os.path.join(receiver, "hidraw", "hidraw*")))
    return "/dev/" + os.path.basename(nodes[0]) if nodes else None


def _open(path):
    try:
        return os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except PermissionError as e:
        raise device.DeviceError(f"no permission to open {path}; install the udev rule") from e
    except FileNotFoundError as e:
        raise device.NotFound(f"{path} is gone") from e
    except OSError as e:
        raise device.DeviceError(f"cannot open {path}: {e}") from e


class LogitechMouse:
    """HID++ 2.0 channel to one Logitech mouse. Thread-safe."""

    def __init__(self, model, path, receiver_path=None):
        self.model = model
        self.path = path
        self.receiver_path = receiver_path
        self.fd = _open(path)
        self._lock = threading.RLock()
        self._features = {}
        self._description = None
        self._batch = None  # hidpp.Profile being edited inside batch()

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- raw I/O ---

    @contextlib.contextmanager
    def _exclusive(self):
        # The same cross-process lock as device.Mouse, so the app, the CLI and
        # the service never interleave a request with another's reply.
        with self._lock, open(device.LOCK_PATH, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _drain(self, fd):
        while True:
            try:
                os.read(fd, REPORT_READ_LEN)
            except BlockingIOError:
                return

    def _call(self, index, function, *params, timeout=QUERY_TIMEOUT_S):
        with self._exclusive():
            try:
                self._drain(self.fd)
                os.write(self.fd, hidpp.request(index, function, *params))
                deadline = time.monotonic() + timeout
                while (left := deadline - time.monotonic()) > 0:
                    ready, _, _ = select.select([self.fd], [], [], left)
                    if not ready:
                        break
                    reply = hidpp.match_reply(os.read(self.fd, REPORT_READ_LEN),
                                              index, function)
                    if reply is False:
                        break  # the receiver says the mouse isn't there
                    if reply is not None:
                        return reply
            except OSError as e:  # EIO while the receiver resets or is unplugged
                raise device.DeviceError(f"read failed: {e}") from e
        raise device.MouseUnreachable("mouse is asleep, off or not paired")

    def feature(self, feature_id):
        """The index of a feature in this mouse's table (cached)."""
        if feature_id not in self._features:
            reply = self._call(0, 0, feature_id >> 8, feature_id & 0xFF)
            if reply[0] == 0:
                raise device.DeviceError(f"the {self.model.name} lacks feature 0x{feature_id:04X}")
            self._features[feature_id] = reply[0]
        return self._features[feature_id]

    def call(self, feature_id, function, *params):
        return self._call(self.feature(feature_id), function, *params)

    # --- receiver ---

    def radio_status(self):
        return p.RADIO_LINKED if self.linked() else p.RADIO_UNLINKED[0]

    def linked(self):
        try:
            self._call(0, 1, 0, 0, 0x5A, timeout=0.5)  # root ping
            return True
        except device.MouseUnreachable:
            return False

    def receiver_version(self):
        if not self.receiver_path:
            return "unknown"
        try:
            fd = _open(self.receiver_path)
        except device.DeviceError:  # optional: no udev rule for this receiver
            return "unknown"
        try:
            with self._exclusive():
                parts = [self._register(fd, 0xF1, sub) for sub in (0x01, 0x02)]
        finally:
            os.close(fd)
        if None in parts:
            return "unknown"
        return hidpp.decode_receiver_version(*parts)

    def _register(self, fd, register, sub):
        self._drain(fd)
        os.write(fd, hidpp.register_read(register, sub))
        deadline = time.monotonic() + QUERY_TIMEOUT_S
        while (left := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                return None
            r = os.read(fd, REPORT_READ_LEN)
            if r[:5] == bytes([hidpp.REPORT_SHORT, 0xFF, 0x81, register, sub]):
                return r[5:7]
            if r[:2] == bytes([hidpp.REPORT_SHORT, 0xFF]) and r[2] == hidpp.ERROR_10:
                return None
        return None

    def pair(self):
        raise device.DeviceError(f"Mousework can't pair the {self.model.name}; "
                                 "use Solaar to pair Logitech receivers")

    wireless_reset = pair

    # --- reading ---

    def mouse_version(self):
        count = self.call(hidpp.FIRMWARE_INFO, 0)[0]
        for entity in range(count):
            kind, text = hidpp.decode_firmware(self.call(hidpp.FIRMWARE_INFO, 1, entity))
            if kind == 0:  # main application
                return text
        return "unknown"

    def battery(self):
        return hidpp.decode_battery(self.call(hidpp.BATTERY_STATUS, 0))

    def cpi_table(self):
        presets = self._profile().dpi
        if not presets:
            raise ValueError("onboard profile has no DPI values")
        index = self.call(hidpp.ONBOARD_PROFILES, hidpp.OB_GET_DPI_INDEX)[0]
        active = presets[min(index, len(presets) - 1)]
        # Mousework keeps presets sorted (protocol.make_cpi_table); a profile
        # written by other software may not be.
        values = sorted(set(presets))
        return p.CpiTable(values, values.index(active) + 1)

    def polling_hz(self):
        return hidpp.decode_report_rate(self.call(hidpp.REPORT_RATE, 1))

    def power(self):
        # No power settings on this mouse (models.Model.power_settings).
        return p.PowerSettings(False, 0, 0, 0)

    def debounce(self):
        raise ValueError(f"the {self.model.name} has no debounce read-back")

    # --- writing ---

    @contextlib.contextmanager
    def batch(self):
        """Collect setting changes and write the profile once, at the end."""
        if self._batch is not None:  # nested: the outer batch writes
            yield
            return
        self._batch = self._profile()
        try:
            yield
            self._commit(self._batch)
        finally:
            self._batch = None

    def _edit(self, change):
        if self._batch is not None:
            change(self._batch)
            return
        profile = self._profile()
        change(profile)
        self._commit(profile)

    def set_cpi_table(self, table):
        self._edit(lambda pr: pr.set_dpi(table.presets, table.active - 1))
        # The index the DPI button moves; live, no flash write.
        self.call(hidpp.ONBOARD_PROFILES, hidpp.OB_SET_DPI_INDEX, table.active - 1)

    def set_polling_hz(self, hz, settle=True):
        if hz not in p.POLLING_HZ:
            raise ValueError("polling rate must be one of 125, 250, 500, 1000")

        def change(pr):
            pr.report_ms = 1000 // hz
        self._edit(change)

    def set_power(self, settings):
        pass  # no power settings on this mouse

    def set_buttons(self, buttons):
        encoded = [hidpp.encode_button(buttons.get(name, p.DEFAULT_BUTTONS[name]))
                   for name in hidpp.BUTTON_SLOTS]

        def change(pr):
            for slot, raw in enumerate(encoded[:pr.button_count]):
                pr.set_button(slot, raw)
        self._edit(change)

    def set_wheel(self, wheel):
        pass  # the wheel isn't remappable (models.Model.wheel_buttons)

    def set_lighting(self, lighting):
        pass

    def set_direct_color(self, rgb):
        pass

    def restart_lighting(self):
        pass

    def save_to_flash(self):
        pass  # every write already lands in flash (models.Model.writes_persist)

    # --- onboard profile ---

    def description(self):
        if self._description is None:
            self._description = hidpp.decode_description(
                self.call(hidpp.ONBOARD_PROFILES, hidpp.OB_GET_DESCRIPTION))
        return self._description

    def read_sector(self, sector):
        """A whole flash sector. Reads stop at the sector's end, so the last
        chunk is read from sector_size - 16."""
        size = self.description().sector_size
        data = bytearray(size)
        offset = 0
        while offset < size:
            start = min(offset, size - hidpp.READ_CHUNK)
            reply = self.call(hidpp.ONBOARD_PROFILES, hidpp.OB_MEMORY_READ,
                              sector >> 8, sector & 0xFF, start >> 8, start & 0xFF)
            data[start:start + hidpp.READ_CHUNK] = reply[:hidpp.READ_CHUNK]
            offset = start + hidpp.READ_CHUNK
        return bytes(data)

    def _try_read_sector(self, sector):
        try:
            return self.read_sector(sector)
        except hidpp.Hidpp20Error as err:
            if err.code == hidpp.ERR_INVALID_ARGUMENT:
                return None  # never written
            raise

    def write_sector(self, sector, data):
        size = self.description().sector_size
        if len(data) != size:
            raise ValueError("sector data must be one whole sector")
        ob = hidpp.ONBOARD_PROFILES
        self.call(ob, hidpp.OB_WRITE_START, sector >> 8, sector & 0xFF, 0, 0,
                  size >> 8, size & 0xFF)
        for start in range(0, size, hidpp.READ_CHUNK):
            self.call(ob, hidpp.OB_WRITE, *data[start:start + hidpp.READ_CHUNK])
        self.call(ob, hidpp.OB_WRITE_END)

    def _rom_sectors(self):
        rom_directory = self.read_sector(hidpp.ROM_DIRECTORY_SECTOR)
        return rom_directory, int.from_bytes(rom_directory[0:2], "big")

    def _profile(self):
        """The user profile Mousework keeps, or the factory one to start from."""
        description = self.description()
        if description.profile_format != 3:
            raise device.DeviceError(
                f"onboard profile format {description.profile_format} isn't supported")
        user = self._try_read_sector(hidpp.USER_PROFILE_SECTOR)
        if user is None or not hidpp.sealed(user):
            _, rom_sector = self._rom_sectors()
            user = self.read_sector(rom_sector)
        return hidpp.Profile(user, description.button_count)

    def _commit(self, profile):
        """Write the profile if it differs from flash, and make it the current one."""
        size = self.description().sector_size
        data = hidpp.seal(bytes(profile))
        written = False
        if self._try_read_sector(hidpp.USER_PROFILE_SECTOR) != data:
            self.write_sector(hidpp.USER_PROFILE_SECTOR, data)
            written = True
        rom_directory, _ = self._rom_sectors()
        directory = hidpp.directory(rom_directory, size)
        if self._try_read_sector(hidpp.DIRECTORY_SECTOR) != directory:
            self.write_sector(hidpp.DIRECTORY_SECTOR, directory)
            written = True
        ob = hidpp.ONBOARD_PROFILES
        onboard = self.call(ob, hidpp.OB_GET_MODE)[0] == hidpp.MODE_ONBOARD
        current = int.from_bytes(self.call(ob, hidpp.OB_GET_CURRENT_PROFILE)[0:2], "big")
        if not written and onboard and current == hidpp.USER_PROFILE_SECTOR:
            return  # already running exactly this profile
        if not onboard:
            self.call(ob, hidpp.OB_SET_MODE, hidpp.MODE_ONBOARD)
        # Selecting the profile again makes the mouse load the new sector,
        # which also resets the DPI index; keep the one in use if it still fits.
        index = self.call(ob, hidpp.OB_GET_DPI_INDEX)[0]
        self.call(ob, hidpp.OB_SET_CURRENT_PROFILE,
                  hidpp.USER_PROFILE_SECTOR >> 8, hidpp.USER_PROFILE_SECTOR & 0xFF)
        if index >= len(profile.dpi):
            index = profile.default_dpi_index
        self.call(ob, hidpp.OB_SET_DPI_INDEX, index)


class EventListener:
    """Turns HID++ notifications into device.EventListener's (code, value, raw).

    The DPI button gives protocol.EVENT_CPI_CHANGED with the 1-based preset,
    the receiver's connection notice EVENT_LINK (1 up, 0 down), and battery
    reports EVENT_BATTERY with the level.
    """

    def __init__(self, callback, mouse_info=None):
        found = mouse_info or find()
        if found is None:
            raise device.NotFound("no supported Logitech mouse found")
        self.model, self.path, _ = found
        self.callback = callback
        self._indexes = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    @property
    def alive(self):
        return self._thread.is_alive()

    def stop(self):
        self._stop.set()

    def _learn_indexes(self):
        """Feature indexes, needed to tell notifications apart. Retried on link-up."""
        try:
            with LogitechMouse(self.model, self.path) as m:
                self._indexes = {m.feature(hidpp.ONBOARD_PROFILES): hidpp.ONBOARD_PROFILES,
                                 m.feature(hidpp.BATTERY_STATUS): hidpp.BATTERY_STATUS}
        except device.DeviceError:
            self._indexes = {}

    def translate(self, r):
        """(code, value) for a notification, or None."""
        if len(r) >= 5 and r[0] == hidpp.REPORT_SHORT and r[2] == hidpp.NOTICE_CONNECTION:
            return p.EVENT_LINK, 0 if r[4] & hidpp.LINK_LOST_BIT else 1
        if len(r) < 5 or r[0] != hidpp.REPORT_LONG or r[3] & 0x0F:
            return None  # not long, or a reply to someone's request
        feature, function = self._indexes.get(r[2]), r[3] >> 4
        if feature == hidpp.ONBOARD_PROFILES and function == hidpp.OB_EVENT_DPI_INDEX:
            return p.EVENT_CPI_CHANGED, r[4] + 1
        if feature == hidpp.BATTERY_STATUS and function == 0:
            battery = hidpp.decode_battery(r[4:])
            return (p.EVENT_BATTERY, battery.level) if battery.known else None
        return None

    def _run(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return
        try:
            self._learn_indexes()
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    continue
                try:
                    data = os.read(fd, REPORT_READ_LEN)
                except OSError:
                    return  # device gone
                event = self.translate(data)
                if event is None:
                    continue
                if event == (p.EVENT_LINK, 1) and not self._indexes:
                    self._learn_indexes()
                self.callback(event[0], event[1], data)
        finally:
            os.close(fd)
