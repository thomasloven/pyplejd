import asyncio
import unittest
from types import SimpleNamespace

from pyplejd import PlejdManager
from pyplejd.ble import LastData
from pyplejd.interface.plejd_button import PlejdButton
from pyplejd.interface.plejd_cover import PlejdCover
from pyplejd.interface.plejd_light import PlejdLight
from pyplejd.interface.plejd_motion_sensor import PlejdMotionSensor
from pyplejd.interface.plejd_relay import PlejdRelay
from pyplejd.interface.plejd_scene import PlejdScene
from pyplejd.interface.plejd_thermostat import PlejdThermostat

STATE_AND_LEVEL_COMMANDS = (
    LastData.CMD_OUTPUT_STATE_AND_LEVEL,
    LastData.CMD_GROUP_OUTPUT_STATE_AND_LEVEL,
)


class FakeMesh:
    def __init__(self):
        self.writes = []

    async def write(self, data):
        self.writes.append(data)


def make_device(cls, **attrs):
    device = object.__new__(cls)
    device.address = 7
    device.rxAddress = 0xFF
    device._state = {}
    device._listeners = set()
    for key, value in attrs.items():
        setattr(device, key, value)
    return device


class DeviceParsingTests(unittest.IsolatedAsyncioTestCase):
    async def test_relay_empty_payload_is_ignored(self):
        device = make_device(PlejdRelay)
        seen = []
        device.subscribe(seen.append)
        data = LastData(address=7, command=LastData.CMD_GROUP_OUTPUT_STATE)
        await device.parse_lastdata(data)
        self.assertEqual(device._state, {})
        self.assertEqual(seen, [])

    async def test_light_short_payload_is_ignored(self):
        device = make_device(PlejdLight, colortemp=None)
        seen = []
        device.subscribe(seen.append)
        for command in STATE_AND_LEVEL_COMMANDS:
            data = LastData(address=7, command=command)
            await device.parse_lastdata(data)
        self.assertEqual(device._state, {})
        self.assertEqual(seen, [])

    async def test_cover_short_payload_is_ignored(self):
        device = make_device(PlejdCover)
        seen = []
        device.subscribe(seen.append)
        for command in STATE_AND_LEVEL_COMMANDS:
            for payload in ([0x01], [0x01, 0x02]):
                data = LastData(address=7, command=command, payload=payload)
                await device.parse_lastdata(data)
        self.assertEqual(device._state, {})
        self.assertEqual(seen, [])

        data = LastData(
            address=7,
            command=LastData.CMD_OUTPUT_STATE_AND_LEVEL,
            payload=[0x01, 0x7F, 0x00],
        )
        await device.parse_lastdata(data)
        self.assertAlmostEqual(device._state["position"], 100.0)
        self.assertEqual(len(seen), 1)

    async def test_thermostat_short_payload_is_ignored(self):
        device = make_device(PlejdThermostat, regulation_mode="TEMP", limits={})
        seen = []
        device.subscribe(seen.append)
        for command in STATE_AND_LEVEL_COMMANDS:
            for payload in ([0x01], [0x01, 0x02]):
                data = LastData(address=7, command=command, payload=payload)
                await device.parse_lastdata(data)
        for payload in ([0x01], [0x00, 0x01, 0x02, 0x03, 0x04]):
            data = LastData(
                address=7,
                command=LastData.CMD_TRM_TEMPERATURE_REGULATING_SETPOINT,
                payload=payload,
            )
            await device.parse_lastdata(data)
            data = LastData(
                address=7,
                command=LastData.CMD_TRM_PWM_DUTY,
                payload=payload,
            )
            await device.parse_lastdata(data)
        self.assertEqual(device._state, {})
        self.assertEqual(seen, [])

        data = LastData(
            address=7,
            command=LastData.CMD_OUTPUT_STATE_AND_LEVEL,
            payload=[0x01, 0x10, 0x20],
        )
        await device.parse_lastdata(data)
        self.assertEqual(device._state["current"], 0x20 - 10)
        self.assertEqual(len(seen), 1)

    async def test_button_empty_and_short_payload_is_ignored(self):
        settings = SimpleNamespace(input=1)
        device = make_device(PlejdButton, deviceAddress=7, settings=settings)
        seen = []
        device.subscribe(seen.append)
        for payload in ([], [7]):
            data = LastData(
                address=7, command=LastData.CMD_EVENT_FIRED, payload=payload
            )
            await device.parse_lastdata(data)
        self.assertEqual(seen, [])

        data = LastData(address=7, command=LastData.CMD_EVENT_FIRED, payload=[7, 1])
        await device.parse_lastdata(data)
        self.assertEqual(seen[-1]["action"], "press")
        self.assertEqual(seen[-1]["button"], 1)

    async def test_scene_empty_payload_is_ignored(self):
        device = make_device(PlejdScene, index=3)
        seen = []
        device.subscribe(seen.append)
        await device.parse_lastdata(
            LastData(address=7, command=LastData.CMD_SCENE)
        )
        self.assertEqual(seen, [])

        await device.parse_lastdata(
            LastData(address=7, command=LastData.CMD_SCENE, payload=[3])
        )
        self.assertEqual(seen[-1]["triggered"], True)

    async def test_motion_sensor_empty_lux_payload_is_ignored(self):
        device = make_device(PlejdMotionSensor, _mesh=FakeMesh(), cooldown=None)
        seen = []
        device.subscribe(seen.append)
        # MiniPkg header 0x76: type 6 (lux), length field 7 -> no payload bytes.
        data = LastData(bytearray([7, 0x01, 0x10, 0x04, 0x20, 0x76]))
        await device.parse_lastdata(data)
        self.assertNotIn("bright", device._state)
        self.assertEqual(len(seen), 1)


class FailingDevice:
    address = 7
    rxAddress = 0xFF

    def __init__(self):
        self.received = []

    async def parse_lastdata(self, data):
        self.received.append(data)
        raise IndexError("payload")


class HealthyDevice:
    address = 7
    rxAddress = 0xFF

    def __init__(self):
        self.received = []

    async def parse_lastdata(self, data):
        self.received.append(data)


class CancellingDevice:
    address = 7
    rxAddress = 0xFF

    def __init__(self):
        self.received = []

    async def parse_lastdata(self, data):
        self.received.append(data)
        raise asyncio.CancelledError


class ManagerCallbackTests(unittest.IsolatedAsyncioTestCase):
    def make_manager(self, devices):
        manager = object.__new__(PlejdManager)
        manager.devices = devices
        return manager

    async def test_one_failing_device_does_not_hide_message_from_others(self):
        failing = FailingDevice()
        healthy = HealthyDevice()
        manager = self.make_manager([failing, healthy])
        data = LastData(
            address=7, command=LastData.CMD_GROUP_OUTPUT_STATE_AND_LEVEL
        )
        with self.assertLogs("pyplejd", level="ERROR") as logs:
            await manager.lastdata_callback(data)
        self.assertEqual(failing.received, [data])
        self.assertEqual(healthy.received, [data])
        self.assertTrue(any("7" in line for line in logs.output))

    async def test_broadcast_address_reaches_devices_after_a_failure(self):
        failing = FailingDevice()
        healthy = HealthyDevice()
        manager = self.make_manager([failing, healthy])
        data = LastData(address=0, command=LastData.CMD_GROUP_OUTPUT_STATE)
        with self.assertLogs("pyplejd", level="ERROR"):
            await manager.lastdata_callback(data)
        self.assertEqual(len(failing.received), 1)
        self.assertEqual(len(healthy.received), 1)

    async def test_cancellation_is_not_swallowed(self):
        manager = self.make_manager([CancellingDevice(), HealthyDevice()])
        data = LastData(address=7, command=LastData.CMD_GROUP_OUTPUT_STATE)
        with self.assertRaises(asyncio.CancelledError):
            await manager.lastdata_callback(data)


if __name__ == "__main__":
    unittest.main()
