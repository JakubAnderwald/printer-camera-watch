import pytest


@pytest.fixture
def fake(cameras):
    return cameras["side"].onvif


def test_move_is_relative_and_measured(cli, fake):
    code, out, _ = cli.json("move", "side", "--pan", "36", "--tilt", "-5.7")
    assert code == 0 and out["driver"] == "onvif" and out["limited"] is False
    assert (round(fake.pan, 3), round(fake.tilt, 3)) == (0.2, -0.1)
    assert (out["measured_pan"], out["measured_tilt"]) == (36, -5.7)
    cli.json("move", "side", "--pan", "-18")
    assert round(fake.pan, 3) == 0.1


def test_move_stops_at_the_limit(cli, fake):
    _, out, _ = cli.json("move", "side", "--pan", "500")
    assert out["limited"] and out["pan"] == 180 and fake.pan == 1
    _, out, _ = cli.json("move", "side", "--pan", "10")
    assert out["limited"] and out["pan"] == 0 and fake.calls.count("RelativeMove") == 1
    cli.configure(pan_max=90)
    fake.pan = 0
    _, out, _ = cli.json("move", "side", "--pan", "120")
    assert out["pan"] == 90 and round(fake.pan, 3) == 0.5


def test_move_without_position_reports_and_with_absolute_only(cli, fake):
    fake.reports_position = False
    code, out, _ = cli.json("move", "side", "--pan", "18")
    assert code == 0 and round(fake.pan, 3) == 0.1 and out["measured_pan"] is None
    fake.reset()
    fake.relative_supported = False
    fake.pan = 0.3
    assert cli.json("move", "side", "--pan", "18")[0] == 0
    assert round(fake.pan, 3) == 0.4 and "AbsoluteMove" in fake.calls


def test_positions(cli, fake):
    assert cli.json("position", "list", "side")[1]["positions"] == []
    cli.json("position", "save", "side", "whole-print")
    cli.json("move", "side", "--pan", "36")
    cli.json("position", "save", "side", "first-layer")
    assert cli.json("position", "list", "side")[1]["positions"] == ["first-layer", "whole-print"]
    assert cli.json("position", "go", "side", "whole-print")[0] == 0 and fake.pan == 0
    cli.json("position", "save", "side", "first-layer")  # overwrites
    assert len(fake.presets) == 2 and dict((n, p) for n, p, _ in fake.presets.values())["first-layer"] == 0
    code, out, _ = cli.json("position", "go", "side", "nowhere")
    assert code == 1 and out["error"]["code"] == "unknown_position"


@pytest.mark.parametrize("mode,ir_cut", [("on", "OFF"), ("off", "ON"), ("auto", "AUTO")])
def test_night(cli, fake, mode, ir_cut):
    fake.ir_cut = "?"
    fake.ir_cut = "AUTO" if mode != "auto" else "ON"
    assert cli.json("night", "side", mode)[0] == 0 and fake.ir_cut == ir_cut


def test_night_that_the_camera_silently_ignores_is_an_error(cli, fake):
    fake.ignores_night = True
    cli.configure(driver="onvif")
    code, out, _ = cli.json("night", "side", "on")
    assert code == 1 and out["error"]["code"] == "unsupported"


def test_wrong_password_is_tried_once_and_never_with_the_other_driver(cli, fake):
    cli.set_password("side", "not-the-password")
    code, out, _ = cli.json("move", "side", "--pan", "5")
    assert code == 1 and out["error"]["code"] == "auth_failed" and "Tapo protocol" not in out["error"]["message"]
    assert "RelativeMove" not in fake.calls


def test_unconfirmed_move_is_not_repeated_by_the_other_driver(cli, fake):
    fake.hang_on = "RelativeMove"
    code, out, result = cli.json("move", "side", "--pan", "5", "--timeout", "5")
    assert code == 1 and out["error"]["code"] == "timeout" and "may have" in out["error"]["message"]
    assert fake.calls.count("RelativeMove") == 1 and result.seconds < 6.5


def test_no_onvif_pan_tilt_falls_back_to_tapo(cli, fake):
    fake.has_ptz = False  # as reported for firmware 1.5.x; nothing listens on the Tapo port here
    code, out, _ = cli.json("move", "side", "--pan", "5")
    assert code == 1 and out["error"]["code"] == "control_unavailable"
    assert "no pan/tilt over ONVIF" in out["error"]["message"] and "Tapo protocol" in out["error"]["message"]
