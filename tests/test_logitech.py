"""Logitech G305 over HID++ 2.0 (hidpp.py, logitech.py).

The byte strings come from a real G305 (firmware RQM 78.00.B0004 behind a
c53f receiver): its factory profile and the notifications it sent.
"""

import unittest
from unittest import mock

from mousework import device, hidpp, logitech, models, profiles, status
from mousework import protocol as p
from mousework.profiles import Profile

G305 = models.LOGITECH_G305
SECTOR_SIZE = 255

# ROM sector 0x0101 as read from the mouse; the rest of the sector is 0xFF
# apart from the lighting bytes at 208.
ROM_PROFILE = bytearray(b"\xff" * SECTOR_SIZE)
ROM_PROFILE[0:17] = bytes.fromhex("01 01 00 90 01 20 03 40 06 80 0c 00 00 ff ff ff ff")
ROM_PROFILE[17] = 0x00
ROM_PROFILE[32:56] = bytes.fromhex(
    "80 01 00 01 80 01 00 02 80 01 00 04 80 01 00 08 80 01 00 10 90 05 00 00")
ROM_PROFILE[208:230] = bytes.fromhex(
    "00 00 00 00 00 00 1f 40 00 00 00 00 00 00 00 00 00 1f 40 00 00 00")
ROM_PROFILE = bytes(ROM_PROFILE)
ROM_DIRECTORY = bytes.fromhex("01 01 01 ff ff ff").ljust(SECTOR_SIZE, b"\xff")


class EncodingTests(unittest.TestCase):
    def test_reads_the_factory_profile(self):
        pr = hidpp.Profile(ROM_PROFILE, 6)
        self.assertEqual(pr.report_ms, 1)
        self.assertEqual(pr.dpi, [400, 800, 1600, 3200])
        self.assertEqual(pr.default_dpi_index, 1)
        actions = [p.format_action(hidpp.decode_button(pr.button(i))) for i in range(6)]
        self.assertEqual(actions, list(hidpp.BUTTON_SLOTS))

    def test_set_dpi_pads_unused_slots_with_zero(self):
        pr = hidpp.Profile(ROM_PROFILE, 6)
        pr.set_dpi([450, 12000], 1)
        self.assertEqual(pr.dpi, [450, 12000])
        self.assertEqual(bytes(pr)[3:13], bytes.fromhex("c2 01 e0 2e 00 00 00 00 00 00"))
        self.assertEqual(pr.default_dpi_index, 1)

    def test_seal_and_check(self):
        sector = hidpp.seal(ROM_PROFILE)
        self.assertTrue(hidpp.sealed(sector))
        self.assertEqual(sector[:-2], ROM_PROFILE[:-2])
        self.assertFalse(hidpp.sealed(ROM_PROFILE))  # the ROM sector carries no CRC
        broken = bytearray(sector)
        broken[0] ^= 1
        self.assertFalse(hidpp.sealed(bytes(broken)))

    def test_crc_ccitt_check_value(self):
        self.assertEqual(hidpp.crc16(b"123456789"), 0x29B1)

    def test_directory_copies_the_factory_entry_flags(self):
        d = hidpp.directory(ROM_DIRECTORY, SECTOR_SIZE)
        self.assertEqual(d[:6], bytes.fromhex("00 01 01 ff ff ff"))
        self.assertEqual(len(d), SECTOR_SIZE)
        self.assertTrue(hidpp.sealed(d))

    def test_button_round_trips(self):
        for action in ("left", "right", "middle", "back", "forward", "button6", "cpi",
                       "disabled", "media:mute", "media:volume-up", "key:ctrl+c",
                       "key:ctrl+shift+alt+f13", "key:super"):
            binding = p.parse_action(action)
            raw = hidpp.encode_button(binding)
            self.assertEqual(len(raw), 4)
            self.assertEqual(p.format_action(hidpp.decode_button(raw)), action, action)

    def test_keyboard_button_bytes(self):
        raw = hidpp.encode_button(p.parse_action("key:ctrl+shift+c"))
        self.assertEqual(raw, bytes([0x80, 0x02, 0x03, 0x06]))

    def test_wheel_actions_are_refused(self):
        with self.assertRaises(ValueError):
            hidpp.encode_button(p.parse_action("wheel-up"))

    def test_decodes_versions_and_battery(self):
        r = bytes.fromhex("00 52 51 4d 78 00 00 04 01 40 74 5c da a6 ff 00")
        self.assertEqual(hidpp.decode_firmware(r), (0, "RQM 78.00.B0004"))
        self.assertEqual(hidpp.decode_receiver_version(b"\x55\x02", b"\x00\x09"),
                         "55.02.B0009")
        self.assertEqual(hidpp.decode_battery(bytes([0x5A, 0x32, 0])), p.Battery(90, 0))
        self.assertEqual(hidpp.decode_battery(bytes([0, 0, 0])).level, p.BATTERY_UNKNOWN)
        self.assertEqual(hidpp.decode_report_rate(b"\x08"), 125)

    def test_description(self):
        d = hidpp.decode_description(bytes.fromhex("01 03 01 01 01 06 06 00 ff 0a 02"))
        self.assertEqual(d, hidpp.OnboardDescription(3, 1, 6, 255))

    def test_match_reply(self):
        reply = bytes.fromhex("11 01 07 5d 02") + bytes(15)
        self.assertEqual(hidpp.match_reply(reply, 7, 5)[0], 2)
        self.assertIsNone(hidpp.match_reply(reply, 7, 4))
        solaar = bytes.fromhex("11 01 07 5b 02") + bytes(15)  # someone else's request
        self.assertIsNone(hidpp.match_reply(solaar, 7, 5))
        with self.assertRaises(hidpp.Hidpp20Error) as err:
            hidpp.match_reply(bytes.fromhex("11 01 ff 07 5d 02") + bytes(14), 7, 5)
        self.assertEqual(err.exception.code, hidpp.ERR_INVALID_ARGUMENT)
        self.assertIs(hidpp.match_reply(bytes.fromhex("10 01 8f 07 5d 08 00"), 7, 5), False)

    def test_request_layout(self):
        r = hidpp.request(7, hidpp.OB_MEMORY_READ, 1, 1, 0, 16)
        self.assertEqual(r[:8], bytes([0x11, 0xFF, 7, 0x5D, 1, 1, 0, 16]))
        self.assertEqual(len(r), hidpp.LONG_LEN)


class FakeG305(logitech.LogitechMouse):
    """A G305 with simulated flash, answering LogitechMouse.call()."""

    def __init__(self):
        self.model = G305
        self.path = "/dev/null"
        self.receiver_path = None
        self.fd = None
        self._lock = mock.MagicMock()
        self._features = {}
        self._description = None
        self._batch = None
        self.flash = {0x0100: ROM_DIRECTORY, 0x0101: ROM_PROFILE}
        self.mode, self.current, self.dpi_index = 1, 0x0101, 1
        self.writes = []  # sectors written
        self.reselects = 0
        self._writing = None

    def linked(self):
        return True

    def call(self, feature_id, function, *params):
        if feature_id == hidpp.ONBOARD_PROFILES:
            return self._onboard(function, params)
        if feature_id == hidpp.REPORT_RATE:
            return bytes([self.flash.get(self.current, ROM_PROFILE)[0]])
        if feature_id == hidpp.BATTERY_STATUS:
            return bytes([0x5A, 0x32, 0x00])
        raise AssertionError(f"unexpected feature 0x{feature_id:04X}")

    def _onboard(self, fn, params):
        if fn == hidpp.OB_GET_DESCRIPTION:
            return bytes.fromhex("01 03 01 01 01 06 06 00 ff 0a 02")
        if fn == hidpp.OB_MEMORY_READ:
            sector, offset = params[0] << 8 | params[1], params[2] << 8 | params[3]
            if sector not in self.flash or offset + 16 > SECTOR_SIZE:
                raise hidpp.Hidpp20Error(hidpp.ERR_INVALID_ARGUMENT)
            return self.flash[sector][offset:offset + 16]
        if fn == hidpp.OB_WRITE_START:
            self._writing = (params[0] << 8 | params[1], bytearray())
            return b"\0"
        if fn == hidpp.OB_WRITE:
            self._writing[1].extend(params)
            return b"\0"
        if fn == hidpp.OB_WRITE_END:
            sector, data = self._writing
            self.flash[sector] = bytes(data[:SECTOR_SIZE])
            self.writes.append(sector)
            return b"\0"
        if fn == hidpp.OB_GET_MODE:
            return bytes([self.mode])
        if fn == hidpp.OB_SET_MODE:
            self.mode = params[0]
            return b"\0"
        if fn == hidpp.OB_GET_CURRENT_PROFILE:
            return self.current.to_bytes(2, "big")
        if fn == hidpp.OB_SET_CURRENT_PROFILE:
            self.current = params[0] << 8 | params[1]
            self.reselects += 1
            return b"\0"
        if fn == hidpp.OB_GET_DPI_INDEX:
            return bytes([self.dpi_index])
        if fn == hidpp.OB_SET_DPI_INDEX:
            self.dpi_index = params[0]
            return b"\0"
        raise AssertionError(f"unexpected onboard function {fn}")


class MouseTests(unittest.TestCase):
    def test_reads_cpi_from_the_factory_profile(self):
        m = FakeG305()
        self.assertEqual(m.cpi_table(), p.CpiTable([400, 800, 1600, 3200], 2))
        self.assertEqual(m.polling_hz(), 1000)
        self.assertEqual(m.writes, [])

    def test_first_write_creates_profile_and_directory(self):
        m = FakeG305()
        m.set_polling_hz(500)
        self.assertEqual(m.writes, [hidpp.USER_PROFILE_SECTOR, hidpp.DIRECTORY_SECTOR])
        self.assertEqual(m.current, hidpp.USER_PROFILE_SECTOR)
        self.assertTrue(hidpp.sealed(m.flash[1]))
        self.assertEqual(m.flash[1][0], 2)
        self.assertEqual(m.flash[1][1:253], ROM_PROFILE[1:253])  # the rest kept
        self.assertEqual(m.polling_hz(), 500)

    def test_unchanged_settings_write_nothing(self):
        m = FakeG305()
        m.set_polling_hz(500)
        m.writes.clear()
        reselects = m.reselects
        m.set_polling_hz(500)
        m.set_buttons({})
        self.assertEqual(m.writes, [])
        self.assertEqual(m.reselects, reselects)

    def test_batch_writes_once(self):
        m = FakeG305()
        with m.batch():
            m.set_polling_hz(250)
            m.set_cpi_table(p.make_cpi_table([800, 1600], 1600, models.cpi_limits(G305)))
            m.set_buttons({"back": p.parse_action("key:ctrl+c")})
            self.assertEqual(m.writes, [])
        self.assertEqual(m.writes.count(hidpp.USER_PROFILE_SECTOR), 1)
        self.assertEqual(m.cpi_table(), p.CpiTable([800, 1600], 2))
        self.assertEqual(m.dpi_index, 1)
        self.assertEqual(hidpp.Profile(m.flash[1], 6).button(3), bytes([0x80, 2, 1, 6]))

    def test_cpi_index_kept_when_it_still_fits(self):
        m = FakeG305()
        m.dpi_index = 3
        m.set_polling_hz(125)
        self.assertEqual(m.dpi_index, 3)

    def test_broken_user_sector_starts_from_the_factory_profile(self):
        m = FakeG305()
        m.flash[1] = b"\0" * SECTOR_SIZE  # fails its CRC
        self.assertEqual(m.cpi_table().presets, [400, 800, 1600, 3200])

    def test_host_mode_is_switched_back_to_onboard(self):
        m = FakeG305()
        m.mode = hidpp.MODE_HOST
        m.set_polling_hz(500)
        self.assertEqual(m.mode, hidpp.MODE_ONBOARD)

    def test_power_and_lighting_do_nothing(self):
        m = FakeG305()
        m.set_power(p.PowerSettings())
        m.set_lighting(p.Lighting())
        m.set_wheel({})
        m.save_to_flash()
        self.assertEqual(m.writes, [])

    def test_pairing_is_refused(self):
        with self.assertRaises(device.DeviceError):
            FakeG305().pair()


class EventTests(unittest.TestCase):
    def setUp(self):
        self.listener = logitech.EventListener(lambda *a: None, mouse_info=(G305, "x", None))
        self.listener._indexes = {7: hidpp.ONBOARD_PROFILES, 5: hidpp.BATTERY_STATUS}

    def translate(self, text):
        return self.listener.translate(bytes.fromhex(text))

    def test_dpi_button(self):
        self.assertEqual(self.translate("11 01 07 10 03" + " 00" * 15),
                         (p.EVENT_CPI_CHANGED, 4))

    def test_link(self):
        self.assertEqual(self.translate("10 01 41 0d 72 74 40"), (p.EVENT_LINK, 0))
        self.assertEqual(self.translate("10 01 41 0d b2 74 40"), (p.EVENT_LINK, 1))

    def test_battery(self):
        self.assertEqual(self.translate("11 01 05 00 5a 32 00" + " 00" * 13),
                         (p.EVENT_BATTERY, 90))

    def test_replies_are_not_events(self):
        self.assertIsNone(self.translate("11 01 07 4b 01 01" + " 00" * 14))  # Solaar's reply
        self.assertIsNone(self.translate("11 01 ff 07 5b 02" + " 00" * 14))


class ProfileTests(unittest.TestCase):
    def test_polling_ignores_high_efficiency(self):
        pr = Profile(high_efficiency=True, polling_hz=500)
        self.assertEqual(profiles.polling_target(pr, G305), 500)

    def test_validate_uses_the_model_limits(self):
        Profile(cpi_presets=[450, 12000], active_cpi=450).validate(G305)
        with self.assertRaises(ValueError):
            Profile(cpi_presets=[100], active_cpi=100).validate(G305)
        with self.assertRaises(ValueError):
            Profile(cpi_presets=[450], active_cpi=450).validate()  # Rival steps of 100
        Profile(cpi_presets=[18000], active_cpi=18000).validate()

    def test_validate_refuses_scroll_on_a_button(self):
        pr = Profile()
        pr.buttons["back"] = "wheel-up"
        pr.validate()  # fine on a Rival
        with self.assertRaises(ValueError):
            pr.validate(G305)

    def test_apply_writes_one_profile(self):
        m = FakeG305()
        pr = Profile(cpi_presets=[800, 1600], active_cpi=800, polling_hz=250,
                     managed=["buttons", "lighting"])
        with mock.patch.object(profiles.time, "sleep"):
            profiles.apply(pr, m)
        self.assertEqual(m.writes.count(hidpp.USER_PROFILE_SECTOR), 1)
        self.assertEqual(m.polling_hz(), 250)
        self.assertEqual(m.cpi_table(), p.CpiTable([800, 1600], 1))

    def test_reconnect_writes_nothing_when_the_mouse_matches(self):
        m = FakeG305()
        pr = Profile(cpi_presets=[400, 800, 1600, 3200], active_cpi=800, polling_hz=1000,
                     managed=["buttons"])
        with mock.patch.object(profiles.time, "sleep"):
            profiles.apply(pr, m)
            m.writes.clear()
            profiles.reconcile(pr, m)
            profiles.resend_volatile(pr, m)
        self.assertEqual(m.writes, [])

    def test_import_reads_cpi_and_polling_only(self):
        m = FakeG305()
        pr = Profile(polling_hz=125, sleep_minutes=7)
        profiles.import_from_device(pr, m)
        self.assertEqual((pr.cpi_presets, pr.active_cpi, pr.polling_hz, pr.sleep_minutes),
                         ([400, 800, 1600, 3200], 800, 1000, 7))


class StatusTests(unittest.TestCase):
    def test_power_is_null(self):
        m = FakeG305()
        m.mouse_version = lambda: "RQM 78.00.B0004"
        m.receiver_version = lambda: "55.02.B0009"
        m.close = lambda: None
        result = status.collect(lambda: m, bluetooth_present=lambda: False,
                                store_factory=lambda: None, syncing=lambda: None)
        self.assertEqual(result["device"], "Logitech G305")
        self.assertEqual(result["connection"], "receiver")
        self.assertIsNone(result["power"])
        self.assertEqual(result["polling_hz"], 1000)
        self.assertEqual(result["battery"], {"level": 90, "state": "discharging"})


class DiscoveryTests(unittest.TestCase):
    def test_open_mouse_falls_back_to_logitech(self):
        with mock.patch.object(device, "find_receiver", return_value=(None, {})), \
                mock.patch.object(logitech, "find", return_value=(G305, "/dev/hidrawX", None)), \
                mock.patch.object(logitech, "LogitechMouse") as cls:
            device.open_mouse()
        cls.assert_called_once_with(G305, "/dev/hidrawX", None)

    def test_steelseries_receiver_comes_first(self):
        with mock.patch.object(device, "find_receiver",
                               return_value=(models.RIVAL_3_WIRELESS, {p.COMMAND_USAGE: "x"})), \
                mock.patch.object(logitech, "find") as find, \
                mock.patch.object(device, "Mouse") as cls:
            device.open_mouse()
        find.assert_not_called()
        cls.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
