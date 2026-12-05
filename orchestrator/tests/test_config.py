import pytest

from casatron.config import ConfigError, load_config

BASE = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
units:
  - id: casita-1
    name: "Bedroom"
    schedule:
      enabled: true
      on_time: "22:30"
      off_time: "07:00"
      mode: cool
      setpoint_c: 22
      fan: auto
      temp_gate: {enabled: true, above_c: 24.5}
"""


def write(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return p


def test_loads_full_config(cfg):
    assert cfg.mqtt.host == "127.0.0.1"
    assert str(cfg.timezone) == "America/Los_Angeles"
    u = cfg.units[0]
    assert u.id == "casita-1"
    assert u.climate_object_id == "ac"
    assert u.schedule.on_time.hour == 22
    assert u.schedule.on_time.minute == 30
    assert u.schedule.temp_gate.above_c == 24.5


def test_defaults_for_optional_fields(tmp_path):
    cfg = load_config(write(tmp_path, BASE))
    u = cfg.units[0]
    assert u.climate_object_id == "ac"
    assert u.temp_sensor_object_id == "room_temperature"
    assert cfg.db_path == "casatron.db"
    assert cfg.log_file is None


def test_rejects_bad_time(tmp_path):
    with pytest.raises(ConfigError, match="on_time"):
        load_config(write(tmp_path, BASE.replace('"22:30"', '"25:99"')))


def test_rejects_bad_mode(tmp_path):
    with pytest.raises(ConfigError, match="mode"):
        load_config(write(tmp_path, BASE.replace("mode: cool", "mode: banana")))


def test_rejects_duplicate_ids(tmp_path):
    dup = BASE + "  - id: casita-1\n    schedule: {enabled: false}\n"
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(write(tmp_path, dup))


def test_rejects_bad_timezone(tmp_path):
    with pytest.raises(ConfigError, match="timezone"):
        load_config(write(tmp_path, BASE.replace("America/Los_Angeles", "Mars/Olympus")))


def test_rejects_out_of_range_setpoint(tmp_path):
    with pytest.raises(ConfigError, match="setpoint"):
        load_config(write(tmp_path, BASE.replace("setpoint_c: 22", "setpoint_c: 35")))


def test_rejects_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_rejects_no_units(tmp_path):
    with pytest.raises(ConfigError, match="no units"):
        load_config(write(tmp_path, BASE.split("units:")[0]))


# --- remote-only units (no temperature sensor) -------------------------

SENSORLESS = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
units:
  - id: casita-1
    name: "Bedroom"
    temp_sensor_object_id: null
    schedule:
      enabled: true
      on_time: "22:30"
      off_time: "07:00"
      mode: cool
      setpoint_c: 22
      fan: auto
      temp_gate: {enabled: %s, above_c: 24.5}
"""


def test_null_temp_sensor_means_remote_only(tmp_path):
    cfg = load_config(write(tmp_path, SENSORLESS % "false"))
    assert cfg.units[0].temp_sensor_object_id is None


def test_omitted_temp_sensor_still_defaults(tmp_path):
    """Omitting the key must NOT silently turn an existing unit remote-only."""
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.units[0].temp_sensor_object_id == "room_temperature"


def test_rejects_temp_gate_on_sensorless_unit(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, SENSORLESS % "true"))
    assert "casita-1" in str(exc.value)


def test_example_config_loads_with_house():
    from pathlib import Path
    cfg = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert cfg.house is not None and len(cfg.house.floors) == 2
    assert {p.ref for p in cfg.house.devices} == {"casita-1", "living-room", "stairs"}


def test_example_config_loads():
    from pathlib import Path
    cfg = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert cfg.matter.enabled is False
    stairs = next(m for m in cfg.motion_lights if m.id == "stairs")
    assert stairs.mired_range() == (50, 1000)
    assert stairs.gradient is True


def test_features_config(tmp_path):
    from casatron.config import DEFAULT_AC_FEATURES

    assert load_config(write(tmp_path, BASE)).units[0].features == DEFAULT_AC_FEATURES
    p = write(tmp_path, BASE.replace('    name: "Bedroom"\n',
                                     '    name: "Bedroom"\n    features: [quiet]\n'))
    assert load_config(p).units[0].features == ("quiet",)
    p = write(tmp_path, BASE.replace('    name: "Bedroom"\n',
                                     '    name: "Bedroom"\n    features: [beep]\n'))
    with pytest.raises(ConfigError, match="features"):
        load_config(p)


def test_matter_config_defaults_to_disabled(tmp_path):
    from casatron.config import MatterConfig

    m = load_config(write(tmp_path, BASE)).matter
    assert m == MatterConfig()
    assert (m.enabled, m.exclude, m.layout, m.gradient_stops, m.ac_off_timer_presets_min) == (
        False, (), "plain", 5, ())


def test_matter_config_block(tmp_path):
    m = load_config(write(tmp_path, BASE + (
        "matter:\n  enabled: true\n  exclude: [stairs]\n  layout: flat\n"
        "  gradient_stops: 9\n  ac_off_timer_presets_min: [120, 60]\n"))).matter
    assert (m.enabled, m.exclude, m.layout, m.gradient_stops, m.ac_off_timer_presets_min) == (
        True, ("stairs",), "flat", 9, (120, 60))


@pytest.mark.parametrize("layout", ["plain", "composed", "flat"])
def test_matter_layouts(tmp_path, layout):
    m = load_config(write(tmp_path, BASE + f"matter: {{layout: {layout}}}\n")).matter
    assert m.layout == layout


@pytest.mark.parametrize("block", [
    "matter: {enabled: 1}",
    "matter: {layout: tiles}",
    "matter: {gradient_stops: 1}",
    "matter: {gradient_stops: 10}",
    "matter: {ac_off_timer_presets_min: [15]}",
    "matter: {ac_off_timer_presets_min: [0]}",
    "matter: {ac_off_timer_presets_min: [1450]}",
    "matter: {exclude: stairs}",
    "matter: {exclude: [\"\"]}",
    "matter: {enable: true}",
    "matter: [enabled]",
])
def test_matter_config_rejects(tmp_path, block):
    with pytest.raises(ConfigError, match="matter"):
        load_config(write(tmp_path, BASE + block + "\n"))
