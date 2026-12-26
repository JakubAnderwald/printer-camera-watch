"""A stand-in for the C210's ONVIF service: SOAP over HTTP with WS-Security password digests.

It follows the ONVIF WSDLs, not a real C210. It proves our requests are well formed and
that errors are handled; it cannot prove what Tapo's firmware does.
"""

import base64
import hashlib
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree as ET

WSSE = "{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd}"
WSU = "{http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd}"
TT = "{http://www.onvif.org/ver10/schema}"
GENERIC = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/"


class FakeOnvif:
    def __init__(self, username: str, password: str):
        self.username, self.password = username, password
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.reset()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self):
        self.pan = self.tilt = 0.0
        self.ir_cut = "AUTO"
        self.presets: dict[str, tuple[str, float, float]] = {}
        self.calls: list[str] = []
        self.has_ptz = True
        self.reports_position = True
        self.relative_supported = True
        self.ignores_night = False
        self.hang_on: str | None = None
        self.moving_until = 0.0

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _authorized(self, root) -> bool:
        token = root.find(f".//{WSSE}UsernameToken")
        if token is None:
            return False
        nonce = base64.b64decode(token.findtext(f"{WSSE}Nonce"))
        created = token.findtext(f"{WSU}Created").encode()
        digest = base64.b64encode(hashlib.sha1(nonce + created + self.password.encode()).digest()).decode()
        return token.findtext(f"{WSSE}Username") == self.username and token.findtext(f"{WSSE}Password") == digest

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                root = ET.fromstring(self.rfile.read(int(self.headers["Content-Length"])))
                request = root.find("{http://www.w3.org/2003/05/soap-envelope}Body")[0]
                action = request.tag.split("}")[1]
                fake.calls.append(action)
                if action != "GetSystemDateAndTime" and not fake._authorized(root):
                    return self.fault("Sender not Authorized", "ter:NotAuthorized", 400)
                if fake.hang_on == action:
                    time.sleep(30)
                body = getattr(fake, f"on_{action}", lambda r: None)(request)
                if body is None:
                    return self.fault("Optional Action Not Implemented", "ter:ActionNotSupported", 500)
                self.reply(body, 200)

            def fault(self, reason, subcode, status):
                self.reply(
                    f"<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value>{subcode}</s:Value></s:Subcode>"
                    f'</s:Code><s:Reason><s:Text xml:lang="en">{reason}</s:Text></s:Reason></s:Fault>', status)

            def reply(self, body, status):
                data = (
                    '<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
                    'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl" '
                    'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:ter="http://www.onvif.org/ver10/error">'
                    f"<s:Body>{body}</s:Body></s:Envelope>").encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/soap+xml")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler

    # -- device, media ----------------------------------------------------

    def on_GetSystemDateAndTime(self, _):
        # Deliberately 90 s behind: clock differences must not break the login.
        t = datetime.fromtimestamp(time.time() - 90, timezone.utc)
        return (
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:DateTimeType>NTP</tt:DateTimeType>"
            "<tt:DaylightSavings>false</tt:DaylightSavings><tt:UTCDateTime>"
            f"<tt:Time><tt:Hour>{t.hour}</tt:Hour><tt:Minute>{t.minute}</tt:Minute><tt:Second>{t.second}</tt:Second></tt:Time>"
            f"<tt:Date><tt:Year>{t.year}</tt:Year><tt:Month>{t.month}</tt:Month><tt:Day>{t.day}</tt:Day></tt:Date>"
            "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>")

    def on_GetServices(self, _):
        services = {"ver10/device": "device", "ver10/media": "media", "ver20/imaging": "imaging"}
        if self.has_ptz:
            services["ver20/ptz"] = "ptz"
        # The address is wrong on purpose; cameras often announce one that is not usable.
        return "<tds:GetServicesResponse>" + "".join(
            f"<tds:Service><tds:Namespace>http://www.onvif.org/{ns}/wsdl</tds:Namespace>"
            f"<tds:XAddr>http://192.0.2.1:2020/onvif/{path}</tds:XAddr>"
            "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
            for ns, path in services.items()) + "</tds:GetServicesResponse>"

    def on_GetDeviceInformation(self, _):
        return (
            "<tds:GetDeviceInformationResponse><tds:Manufacturer>tp-link</tds:Manufacturer><tds:Model>FAKE-C210</tds:Model>"
            "<tds:FirmwareVersion>0.0.1</tds:FirmwareVersion><tds:SerialNumber>1</tds:SerialNumber>"
            "<tds:HardwareId>1</tds:HardwareId></tds:GetDeviceInformationResponse>")

    def on_GetProfiles(self, _):
        ptz = (
            '<tt:PTZConfiguration token="ptz0"><tt:Name>ptz</tt:Name><tt:UseCount>1</tt:UseCount>'
            "<tt:NodeToken>node0</tt:NodeToken></tt:PTZConfiguration>") if self.has_ptz else ""
        return (
            '<trt:GetProfilesResponse><trt:Profiles token="profile_1" fixed="true"><tt:Name>main</tt:Name>'
            '<tt:VideoSourceConfiguration token="vsc"><tt:Name>v</tt:Name><tt:UseCount>1</tt:UseCount>'
            '<tt:SourceToken>raw_vs1</tt:SourceToken><tt:Bounds x="0" y="0" width="2304" height="1296"/>'
            f"</tt:VideoSourceConfiguration>{ptz}</trt:Profiles></trt:GetProfilesResponse>")

    # -- pan/tilt ---------------------------------------------------------

    def on_GetConfigurationOptions(self, _):
        def space(kind, uri):
            return (f"<tt:{kind}><tt:URI>{GENERIC}{uri}</tt:URI><tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
                    f"<tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange></tt:{kind}>")
        relative = space("RelativePanTiltTranslationSpace", "TranslationGenericSpace") if self.relative_supported else ""
        return (
            "<tptz:GetConfigurationOptionsResponse><tptz:PTZConfigurationOptions><tt:Spaces>"
            + space("AbsolutePanTiltPositionSpace", "PositionGenericSpace") + relative
            + "</tt:Spaces><tt:PTZTimeout><tt:Min>PT1S</tt:Min><tt:Max>PT10S</tt:Max></tt:PTZTimeout>"
            "</tptz:PTZConfigurationOptions></tptz:GetConfigurationOptionsResponse>")

    def on_GetStatus(self, _):
        if not self.reports_position:
            return None
        state = "MOVING" if time.time() < self.moving_until else "IDLE"
        return (
            f'<tptz:GetStatusResponse><tptz:PTZStatus><tt:Position><tt:PanTilt x="{self.pan}" y="{self.tilt}"/></tt:Position>'
            f"<tt:MoveStatus><tt:PanTilt>{state}</tt:PanTilt></tt:MoveStatus>"
            "<tt:UtcTime>2026-01-01T00:00:00Z</tt:UtcTime></tptz:PTZStatus></tptz:GetStatusResponse>")

    def _go(self, pan, tilt):
        assert -1 <= pan <= 1 and -1 <= tilt <= 1, "the program must never send a target outside the range"
        self.pan, self.tilt, self.moving_until = pan, tilt, time.time() + 0.6

    def on_RelativeMove(self, request):
        if not self.relative_supported:
            return None
        by = request.find(f".//{TT}PanTilt")
        self._go(self.pan + float(by.get("x")), self.tilt + float(by.get("y")))
        return "<tptz:RelativeMoveResponse/>"

    def on_AbsoluteMove(self, request):
        to = request.find(f".//{TT}PanTilt")
        self._go(float(to.get("x")), float(to.get("y")))
        return "<tptz:AbsoluteMoveResponse/>"

    @staticmethod
    def _text(request, name):
        return next((e.text for e in request.iter() if e.tag.endswith("}" + name)), None)

    def on_GetPresets(self, _):
        return "<tptz:GetPresetsResponse>" + "".join(
            f'<tptz:Preset token="{token}"><tt:Name>{name}</tt:Name></tptz:Preset>' for token, (name, _, _) in self.presets.items()
        ) + "</tptz:GetPresetsResponse>"

    def on_SetPreset(self, request):
        token = self._text(request, "PresetToken") or str(len(self.presets) + 1)
        self.presets[token] = (self._text(request, "PresetName"), self.pan, self.tilt)
        return f"<tptz:SetPresetResponse><tptz:PresetToken>{token}</tptz:PresetToken></tptz:SetPresetResponse>"

    def on_GotoPreset(self, request):
        self._go(*self.presets[self._text(request, "PresetToken")][1:])
        return "<tptz:GotoPresetResponse/>"

    # -- night mode -------------------------------------------------------

    def on_SetImagingSettings(self, request):
        if not self.ignores_night:
            self.ir_cut = self._text(request, "IrCutFilter")
        return "<timg:SetImagingSettingsResponse/>"

    def on_GetImagingSettings(self, _):
        return (f"<timg:GetImagingSettingsResponse><timg:ImagingSettings><tt:IrCutFilter>{self.ir_cut}</tt:IrCutFilter>"
                "</timg:ImagingSettings></timg:GetImagingSettingsResponse>")
