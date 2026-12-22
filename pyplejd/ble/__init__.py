import asyncio
import binascii
import logging
import os
from datetime import datetime, timedelta
from typing import Callable
import time

from bleak import BleakClient, BleakError
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection, BleakClientWithServiceCache

from .crypto import auth_response, encrypt_decrypt
from . import ble_characteristics as gatt
from . import payload_encode
from .lastdata import LastData, MiniPkg
from .lightlevel import parse_lightlevels, LightLevel
from .ble_characteristics import PLEJD_SERVICE
from .debug import rec_log

_LOGGER = logging.getLogger(__name__)
_CONNECTION_LOG = logging.getLogger("pyplejd.ble.connection")

SLOW_MIN_CONN_INTERVAL = 24  # 24 * 1.25ms = 30ms
SLOW_MAX_CONN_INTERVAL = 40  # 40 * 1.25ms = 50ms
SLOW_CONN_LATENCY = 0  # No latency
SLOW_CONN_TIMEOUT = 800  # 800 * 10ms = 8s


class GentleBleakLient(BleakClientWithServiceCache):

    async def connect(self, *args, **kwargs):

        await super().connect(*args, **kwargs)

        loop = asyncio.get_running_loop()

        await self._reconfigure()

        # habluetooth overrides connection parameters on connection. Twice.
        # So schedule a couple of updates to increase our chances of getting
        # the last one. Thanks to @jongud for the idea
        loop.call_later(5, self._schedule_reconfigure)
        loop.call_later(10, self._schedule_reconfigure)
        loop.call_later(30, self._schedule_reconfigure)

    def _schedule_reconfigure(self):
        loop = asyncio.get_running_loop()
        loop.create_task(self._reconfigure())

    async def _reconfigure(self):
        if self.is_connected:
            await self.set_connection_params(
                SLOW_MIN_CONN_INTERVAL,
                SLOW_MAX_CONN_INTERVAL,
                SLOW_CONN_LATENCY,
                SLOW_CONN_TIMEOUT,
            )


class MeshDevice:
    BLEaddress: str
    connectable: bool
    last_seen: datetime = None
    rssi: int = None
    bleDevice: BLEDevice = None
    is_gateway: bool = False

    def see(self, rssi, bleDevice: BLEDevice) -> bool:
        # Returns true if first seen
        if first_seen := (self.rssi is None):
            self.bleDevice = bleDevice
            self.rssi = rssi

        self.last_seen = datetime.now()
        self.rssi = max(self.rssi, rssi)

        return first_seen

    def update():
        pass


def normalize_address(addr: str) -> str:
    return addr.replace(":", "").upper()


class PlejdMesh:
    def __init__(self, manager):
        self.manager = manager
        self._mesh_devices: dict[str, MeshDevice] = {}
        self._gateway_node: MeshDevice | None = None
        self._crypto_key: bytearray = None
        self._client: BleakClient = None
        self._release_task: asyncio.Task | None = None

        self._ble_lock = asyncio.Lock()

    @property
    def connected(self):
        return self._client is not None

    def expect_device(self, node: MeshDevice = None):
        self._mesh_devices[node.BLEaddress] = node

    def see_device(self, node: BLEDevice, rssi: int) -> bool:
        _CONNECTION_LOG.debug(f"Saw device {node} (rssi: {rssi})")
        addr = normalize_address(node.address)
        if hw := self._mesh_devices.get(addr):
            return hw.see(rssi, node)
        return False

    def set_key(self, key: str):
        self._crypto_key = key

    async def disconnect(self):
        if not self.connected:
            return False

        try:
            await self._client.stop_notify(gatt.PLEJD_LASTDATA)
            await self._client.stop_notify(gatt.PLEJD_LIGHTLEVEL)
            await self._client.disconnect()
        except BleakError:
            pass

        self._client = None
        self.manager.connect_callback(False)

    async def _release(self, client: BleakClient):
        # Bleak's BlueZ backend keeps the D-Bus connection of a dropped client
        # open until disconnect() is called.
        try:
            await client.disconnect()
        except (BleakError, asyncio.TimeoutError) as e:
            _CONNECTION_LOG.debug("Failed to release dropped client: %s", str(e))

    async def connect(self):
        if self.connected:
            return True
        _CONNECTION_LOG.debug("Trying to connect to BLE mesh")

        def _disconnect(client: BleakClient):
            _CONNECTION_LOG.debug("Disconected from BLE mesh (%s)", client)
            # While establish_connection is running it may reuse the client for
            # a retry, so only a client that was in use is released here.
            if client is self._client:
                self._release_task = asyncio.create_task(self._release(client))
            self._client = None
            if self._gateway_node:
                self._gateway_node.is_gateway = False
                self._gateway_node.update()
                self._gateway_node = None
            self.manager.connect_callback(False)

        # Try to connect to nodes in order of decreasing RSSI
        filtered_nodes = filter(
            lambda n: n.connectable and n.rssi is not None,
            self._mesh_devices.values(),
        )
        sorted_nodes = sorted(filtered_nodes, key=lambda n: n.rssi, reverse=True)

        if not sorted_nodes:
            return False
        client = None
        for node in sorted_nodes:
            try:
                _CONNECTION_LOG.debug("Attempting to connect to %s", node)
                client = await establish_connection(
                    GentleBleakLient,
                    node.bleDevice,
                    node.bleDevice.name,
                    disconnected_callback=_disconnect,
                    max_attempts=2,
                )

                if not await self._authenticate(client):
                    await client.disconnect()
                    continue

                self._gateway_node = node
                node.is_gateway = True
                self._gateway_node.update()
                break

            except (BleakError, asyncio.TimeoutError) as e:
                _CONNECTION_LOG.warning("Failed to connect to %s: %s", node, str(e))

        else:
            _CONNECTION_LOG.warning(
                "Failed to connect to plejd mesh - %s", sorted_nodes
            )
            return False

        async def _lastdata_listener(_arg, lastdata: bytearray):
            if not self.connected:
                return

            data = encrypt_decrypt(
                self._crypto_key, self._gateway_node.BLEaddress, lastdata
            )

            ld = LastData(data)
            rec_log(f"lastdata {ld}")
            if (
                ld.command_type == LastData.CMDT_DONT_RESPOND
                or ld.command_type == LastData.CMDT_WRITE
                or ld.command_type & LastData.CMDT_ACK
            ):
                await self.manager.lastdata_callback(ld)

                if ld.command == LastData.CMD_EVENT_FIRED:
                    await self.poll_buttons()

            return True

        async def _lightlevel_listener(_, lightlevel: bytearray):
            if not self.connected:
                return

            rec_log(f"lightlevel {lightlevel}")
            await self.manager.lightlevel_callback(parse_lightlevels(lightlevel))

        await client.start_notify(gatt.PLEJD_LASTDATA, _lastdata_listener)
        await client.start_notify(gatt.PLEJD_LIGHTLEVEL, _lightlevel_listener)
        self._client = client

        self.manager.connect_callback(True)

        await self.poll()
        return True

    async def poll(self):
        if not self.connected:
            return

        _LOGGER.debug("Polling mesh for current state")
        await self._client.write_gatt_char(
            gatt.PLEJD_LIGHTLEVEL, b"\x01", response=True
        )

    async def poll_buttons(self):
        await self.write(LastData(command=LastData.CMD_EVENT_PREPARE).hex)

    async def ping(self):
        async with self._ble_lock:
            if not await self.connect():
                return False
            if not await self._ping(self._client):
                return False

        await self.poll()
        await self.poll_buttons()
        return True

    async def poll_time(self, address: int):
        if not self.connected:
            return

        payloads = payload_encode.request_time(self, address)
        await self.write(payloads)

        retval = await self._client.read_gatt_char(gatt.PLEJD_LASTDATA)
        data = encrypt_decrypt(self._crypto_key, self._gateway_node.BLEaddress, retval)
        ts = int.from_bytes(data[5:9], "little")
        dt = datetime.fromtimestamp(ts)

        now = datetime.now() + timedelta(seconds=3600 * time.daylight)
        if abs(dt - now) > timedelta(seconds=60):
            _LOGGER.debug(f"Device {address} repported the wrong time {dt} ({now=})")
            return True
        return False

    async def broadcast_time(self):
        payloads = payload_encode.set_time(self)
        await self.write(payloads)

    async def write(self, *payloads: list[str]):
        if not self.connected:
            return

        pl = [
            encrypt_decrypt(
                self._crypto_key,
                self._gateway_node.BLEaddress,
                binascii.a2b_hex(payload.replace(" ", "")),
            )
            for payload in payloads
        ]
        _LOGGER.debug(f"Write: {payloads}")
        await self._write(pl)

    async def _write(self, payloads):
        if not self.connected:
            return

        try:
            async with self._ble_lock:
                for payload in payloads:
                    _LOGGER.debug("Writing to plejd mesh: %s", payload.hex())
                    await self._client.write_gatt_char(
                        gatt.PLEJD_DATA, payload, response=True
                    )
        except (BleakError, asyncio.TimeoutError) as e:
            _LOGGER.warning("Writing to plejd mesh failed: %s", str(e))
            return False
        return True

    async def _ping(self, client):
        if client is None:
            return False
        try:
            ping = bytearray(os.urandom(1))
            _LOGGER.debug("Ping(%s)", int.from_bytes(ping, "little"))
            await client.write_gatt_char(gatt.PLEJD_PING, ping, response=True)
            pong = await client.read_gatt_char(gatt.PLEJD_PING)
            _LOGGER.debug("Pong(%s)", int.from_bytes(pong, "little"))
            if (ping[0] + 1) & 0xFF == pong[0]:
                return True
        except (BleakError, asyncio.TimeoutError) as e:
            _LOGGER.warning("Plejd mesh keepalive signal failed: %s", str(e))
        return False

    async def _authenticate(self, client: BleakClient):
        if client is None:
            return False
        try:
            _CONNECTION_LOG.debug("Authenticating with plejd mesh")
            await client.write_gatt_char(gatt.PLEJD_AUTH, b"\x00", response=True)
            _CONNECTION_LOG.debug("Requested auth")
            challenge = await client.read_gatt_char(gatt.PLEJD_AUTH)
            _CONNECTION_LOG.debug("Got challenge")
            response = auth_response(self._crypto_key, challenge)
            await client.write_gatt_char(gatt.PLEJD_AUTH, response, response=True)
            _CONNECTION_LOG.debug("Wrote response")
            if not await self._ping(client):
                _CONNECTION_LOG.debug("Authentication failed!")
                return False
            _CONNECTION_LOG.debug("Authentication successful")
            return True
        except (BleakError, asyncio.TimeoutError) as e:
            _CONNECTION_LOG.warning("Plejd mesh authentication failed: %s", str(e))
        return False
