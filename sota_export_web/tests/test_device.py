import uuid

from app.device import load_or_create_device_id, normalize_device_id


def test_device_id_is_generated_once(tmp_path, monkeypatch):
    monkeypatch.delenv("SOTA_DEVICE_ID", raising=False)
    first = load_or_create_device_id(tmp_path)
    second = load_or_create_device_id(tmp_path)

    assert first == second
    assert uuid.UUID(first).hex == first
    assert (tmp_path / "device_id").read_text(encoding="ascii") == first


def test_device_id_can_be_supplied_by_environment(tmp_path, monkeypatch):
    value = "22222222-2222-4222-8222-222222222222"
    monkeypatch.setenv("SOTA_DEVICE_ID", value)

    assert load_or_create_device_id(tmp_path) == value.replace("-", "")
    assert not (tmp_path / "device_id").exists()
    assert normalize_device_id(value) == value.replace("-", "")
