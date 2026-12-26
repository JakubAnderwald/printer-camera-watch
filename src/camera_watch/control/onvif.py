"""Steering through ONVIF Profile S (port 2020 on Tapo cameras)."""

import asyncio
import logging
from contextlib import asynccontextmanager

from ..config import Camera
from ..errors import AUTH_HINT, THIRD_PARTY_HINT, CameraError, Deadline
from .base import Controller, Move, clamp, find_position, unsupported

logging.getLogger("onvif").setLevel(logging.CRITICAL)
logging.getLogger("zeep").setLevel(logging.CRITICAL)

CONNECT_SECONDS = 6  # leaves time for the other driver within the default 15 s


class OnvifController(Controller):
    name = "onvif"

    def __init__(self, camera: Camera, password: str, deadline: Deadline):
        self.camera, self.password, self.deadline = camera, password, deadline
        self._sent = False  # True once a request that changes something may have reached the camera

    # -- plumbing ---------------------------------------------------------

    def _run(self, action):
        async def session():
            async with self._connect() as camera:
                return await action(camera)

        try:
            return asyncio.run(asyncio.wait_for(session(), self.deadline.cap(self.deadline.seconds, reserve=0.3)))
        except CameraError:
            raise
        except Exception as err:
            raise self._explain(err) from None

    @asynccontextmanager
    async def _connect(self):
        from onvif import ONVIFCamera

        c = self.camera
        camera = ONVIFCamera(c.host, c.onvif_port, c.username, self.password, adjust_time=True, nat_override=True)
        try:
            await asyncio.wait_for(camera.update_xaddrs(), self.deadline.cap(CONNECT_SECONDS, reserve=0.3))
            yield camera
        finally:
            await camera.close()

    def _explain(self, err: Exception) -> CameraError:
        from onvif.exceptions import ONVIFAuthError
        from onvif.util import is_auth_error
        from zeep.exceptions import Fault

        where = f"{self.camera.name} ({self.camera.host}:{self.camera.onvif_port})"
        if isinstance(err, ONVIFAuthError) or is_auth_error(err):
            return CameraError("auth_failed", f"Camera {where} rejected the username or password.", AUTH_HINT)
        if isinstance(err, Fault):  # an explicit refusal: nothing was carried out
            return unsupported(f"Camera {where} refused the request over ONVIF: {err.message}")
        if self._sent:
            return CameraError(
                "timeout" if isinstance(err, TimeoutError) else "control_failed",
                f"Camera {where} did not confirm the request ({type(err).__name__}). It may have carried it out.",
                "Take a photo to check before trying again.",
            )
        return CameraError(
            "control_unavailable", f"Camera {where} does not answer over ONVIF ({type(err).__name__}).", THIRD_PARTY_HINT
        )

    async def _ptz(self, camera):
        profiles = await (await camera.create_media_service()).GetProfiles()
        profile = next((p for p in profiles if getattr(p, "PTZConfiguration", None)), None)
        if profile is None or not any("/ptz/" in ns for ns in camera.xaddrs):
            raise unsupported(f"Camera {self.camera.name} offers no pan/tilt over ONVIF.")
        return await camera.create_ptz_service(), profile

    @staticmethod
    async def _status(ptz, token) -> tuple[float, float, str | None] | None:
        """(pan, tilt, IDLE/MOVING) or None if the camera does not report its position."""
        from zeep.exceptions import Fault

        try:
            status = await ptz.GetStatus({"ProfileToken": token})
        except Fault:
            return None
        where = status and status.Position and status.Position.PanTilt
        if where is None:
            return None
        return where.x, where.y, status.MoveStatus and status.MoveStatus.PanTilt

    async def _wait_until_still(self, ptz, token):
        limit = Deadline(max(0.0, min(8.0, self.deadline.remaining() - 0.5)))
        last = await self._status(ptz, token)
        if last is None:
            await asyncio.sleep(clamp(self.camera.settle_seconds, 0, max(0, limit.remaining())))
            return None
        while limit.remaining() > 0:
            await asyncio.sleep(0.4)
            now = await self._status(ptz, token)
            if now and last and now[:2] == last[:2] and now[2] in (None, "IDLE", "UNKNOWN"):
                return now
            last = now
        raise CameraError("still_moving", f"Camera {self.camera.name} is still moving.", "Take the photo a few seconds later.")

    # -- commands ---------------------------------------------------------

    def info(self) -> dict:
        async def action(camera):
            device = await (await camera.create_devicemgmt_service()).GetDeviceInformation()
            await self._ptz(camera)
            return {"model": device.Model, "firmware": device.FirmwareVersion}

        return self._run(action)

    def move(self, pan: float, tilt: float) -> Move:
        c = self.camera

        async def action(camera):
            ptz, profile = await self._ptz(camera)
            options = await ptz.GetConfigurationOptions({"ConfigurationToken": profile.PTZConfiguration.token})
            spaces = options.Spaces
            relative = spaces.RelativePanTiltTranslationSpace
            absolute = spaces.AbsolutePanTiltPositionSpace
            before = await self._status(ptz, profile.token)
            x, y = pan / c.pan_degrees_per_unit, tilt / c.tilt_degrees_per_unit
            if before:
                low_x, high_x = c.pan_min / c.pan_degrees_per_unit, c.pan_max / c.pan_degrees_per_unit
                low_y, high_y = c.tilt_min / c.tilt_degrees_per_unit, c.tilt_max / c.tilt_degrees_per_unit
                if absolute:
                    low_x, high_x = max(low_x, absolute[0].XRange.Min), min(high_x, absolute[0].XRange.Max)
                    low_y, high_y = max(low_y, absolute[0].YRange.Min), min(high_y, absolute[0].YRange.Max)
                x = clamp(before[0] + x, low_x, high_x) - before[0]
                y = clamp(before[1] + y, low_y, high_y) - before[1]
            if relative:
                x = clamp(x, relative[0].XRange.Min, relative[0].XRange.Max)
                y = clamp(y, relative[0].YRange.Min, relative[0].YRange.Max)
            elif not (absolute and before):
                raise unsupported(f"Camera {c.name} offers no relative movement over ONVIF.")
            sent_pan, sent_tilt = x * c.pan_degrees_per_unit, y * c.tilt_degrees_per_unit
            limited = abs(sent_pan - pan) > 0.05 or abs(sent_tilt - tilt) > 0.05
            result = Move(pan, tilt, round(sent_pan, 2), round(sent_tilt, 2), limited)
            if abs(x) < 1e-4 and abs(y) < 1e-4:
                return result
            self._sent = True
            if relative:
                await ptz.RelativeMove({"ProfileToken": profile.token, "Translation": {"PanTilt": {"x": x, "y": y}}})
            else:
                target = {"x": before[0] + x, "y": before[1] + y}
                await ptz.AbsoluteMove({"ProfileToken": profile.token, "Position": {"PanTilt": target}})
            after = await self._wait_until_still(ptz, profile.token)
            if before and after:
                result.measured_pan = round((after[0] - before[0]) * c.pan_degrees_per_unit, 2)
                result.measured_tilt = round((after[1] - before[1]) * c.tilt_degrees_per_unit, 2)
            return result

        return self._run(action)

    @staticmethod
    async def _presets(ptz, token) -> dict[str, str]:
        return {p.Name or p.token: p.token for p in await ptz.GetPresets({"ProfileToken": token}) or []}

    def positions(self) -> dict[str, str]:
        async def action(camera):
            ptz, profile = await self._ptz(camera)
            return await self._presets(ptz, profile.token)

        return self._run(action)

    def save_position(self, label: str) -> None:
        async def action(camera):
            ptz, profile = await self._ptz(camera)
            request = {"ProfileToken": profile.token, "PresetName": label}
            if existing := (await self._presets(ptz, profile.token)).get(label):
                request["PresetToken"] = existing
            self._sent = True
            await ptz.SetPreset(request)

        self._run(action)

    def go_to_position(self, label: str) -> None:
        async def action(camera):
            ptz, profile = await self._ptz(camera)
            token = find_position(await self._presets(ptz, profile.token), label)
            self._sent = True
            await ptz.GotoPreset({"ProfileToken": profile.token, "PresetToken": token})
            await self._wait_until_still(ptz, profile.token)

        self._run(action)

    def night(self, mode: str) -> None:
        # The IR-cut filter blocks infrared: filter ON is daytime, filter OFF is night vision.
        wanted = {"auto": "AUTO", "on": "OFF", "off": "ON"}[mode]

        async def action(camera):
            if not any("/imaging/" in ns for ns in camera.xaddrs):
                raise unsupported(f"Camera {self.camera.name} offers no night mode over ONVIF.")
            profiles = await (await camera.create_media_service()).GetProfiles()
            token = profiles[0].VideoSourceConfiguration.SourceToken
            imaging = await camera.create_imaging_service()
            await imaging.SetImagingSettings(
                {"VideoSourceToken": token, "ImagingSettings": {"IrCutFilter": wanted}, "ForcePersistence": True}
            )
            # Tapo firmware is known to answer "OK" to ONVIF calls it ignores, so read it back.
            actual = await imaging.GetImagingSettings({"VideoSourceToken": token})
            if actual.IrCutFilter != wanted:
                raise unsupported(f"Camera {self.camera.name} accepted the night mode over ONVIF but did not change it.")

        self._run(action)
