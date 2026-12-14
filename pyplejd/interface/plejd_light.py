from .plejd_device import PlejdOutput, PlejdTraits, PlejdDeviceType
from ..ble import LastData, MiniPkg, LightLevel
from ..ble.debug import rec_log


class PlejdLight(PlejdOutput):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.outputType = PlejdDeviceType.LIGHT
        self.dimmable = PlejdTraits.DIM in self.capabilities

        self.colortemp = None
        if PlejdTraits.TEMP in self.capabilities and (
            ct := self.settings.colorTemperature
        ):
            self.colortemp = [ct.minTemperature, ct.maxTemperature]

    async def parse_lightlevel(self, level: LightLevel):
        state = self._state
        state.update(
            {
                "state": level.state,
                "dim": level.dim >> 8,
            }
        )

        if self.colortemp and "colortemp" not in self._state:
            await self._poll_colortemp()

        for listener in self._listeners:
            listener(self._state)

    async def parse_lastdata(self, data: LastData):
        state = self._state
        match data.command:
            case LastData.CMD_GROUP_OUTPUT_STATE:
                if not data.payload:
                    return
                state["state"] = bool(data.payload[0])

            case (
                LastData.CMD_GROUP_OUTPUT_STATE_AND_LEVEL
                | LastData.CMD_OUTPUT_STATE_AND_LEVEL
            ):
                if not data.payload:
                    return
                state["state"] = bool(data.payload[0])
                if state["state"]:
                    if len(data.payload) > 2:
                        state["dim"] = data.payload[2]
                    else:
                        rec_log(
                            f"Short payload for command 0x{data.command:04x}: {data.hex}",
                            self.address,
                        )

            case LastData.CMD_OUTPUT_SET:
                if not data.payload:
                    return
                for p in data.minipkgs:
                    if p.type == MiniPkg.TPE_WHITEBALANCE:
                        state["colortemp"] = int.from_bytes(p.payload, byteorder="big")

                rec_log(f"MiniPkg:", self.address)
                rec_log(f"{list(data.minipkgs)}", self.address)

            case LastData.CMD_TUNABLE_WHITE_TEMPERATURE:
                if not data.payload:
                    return
                colortemp = int.from_bytes(data.payload, byteorder="little")
                rec_log(f"Received colortemp {colortemp}")
                state["colortemp"] = colortemp

            case _:
                if data.address in [self.address, self.rxAddress]:
                    rec_log(f"Unknown command received: {data.command}", self.address)
                    rec_log(f"    {data.hex}", self.address)
                return

        if self.colortemp and "colortemp" not in self._state:
            await self._poll_colortemp()

        for listener in self._listeners:
            listener(self._state)

    async def turn_on(self, dim=None, colortemp=None):
        if not self._mesh:
            return
        commands: list[LastData] = []
        if dim is not None:
            dim = int(dim)
            commands.append(
                LastData(
                    address=self.address,
                    command=LastData.CMD_GROUP_OUTPUT_STATE_AND_LEVEL,
                    payload=[0x1, dim, dim],
                )
            )
        else:
            commands.append(
                LastData(
                    address=self.address,
                    command=LastData.CMD_GROUP_OUTPUT_STATE,
                    payload=[0x1],
                )
            )
        if colortemp is not None:
            colortemp = int(1e6 / colortemp)
            commands.append(
                LastData(
                    address=self.address,
                    command=LastData.CMD_OUTPUT_SET,
                    payload=[
                        MiniPkg(
                            type=MiniPkg.TPE_SOURCE,
                            payload=[MiniPkg.SRC_MANUAL],
                        ),
                        MiniPkg(
                            type=MiniPkg.TPE_WHITEBALANCE,
                            payload=colortemp.to_bytes(2),
                        ),
                    ],
                )
            )

        await self._mesh.write(*(c.hex for c in commands))
        await self._poll_colortemp()

    async def turn_off(self):
        if not self._mesh:
            return

        cmd = LastData(
            address=self.address,
            command=LastData.CMD_GROUP_OUTPUT_STATE,
            payload=[0x0],
        )
        await self._mesh.write(cmd.hex)

    async def _poll_colortemp(self):
        cmd = LastData(
            address=self.address,
            command=LastData.CMD_TUNABLE_WHITE_TEMPERATURE,
            command_type=LastData.CMDT_READ,
            payload=[0x0],
        )
        await self._mesh.write(cmd.hex)
