"""Cloud device-event tests through the real service and HTTP endpoint."""

import io
import json
import sqlite3
import time
import wave
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app.services import cloud_device_events


def _wait_for_event(mac, event_type, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = cloud_device_events.list_cloud_events_for_mac(mac)
        for event in events:
            if event["event_type"] == event_type:
                return event
        time.sleep(0.02)
    return None


def test_cloud_event_is_persisted_and_listed(recording_store):
    cloud_device_events.persist_cloud_device_event_async(
        "AABBCCDDEEFF", "ping", {"sequence": 1}
    )

    event = _wait_for_event("AABBCCDDEEFF", "ping")
    cloud_device_events.shutdown_cloud_event_writer()

    assert event is not None
    assert event["event_type"] == "ping"
    assert "event_type_id" not in event
    assert event["payload"] == {"sequence": 1}


def test_cloud_event_schema_enforces_the_event_names(recording_store):
    database, _ = recording_store
    insert = "INSERT INTO cloud_device_events (mac, event_type, created_at) VALUES ('AABBCCDDEEFF', ?, 'now')"
    with sqlite3.connect(database) as connection:
        for event_type in ('ping', 'online', 'offline', 'record_begin', 'record_end', 'warning', 'error', 'fatal_error'):
            connection.execute(insert, (event_type,))
        for invalid in (11, 'heartbeat', 'unknown', None):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(insert, (invalid,))


def test_event_io_leaves_table_creation_to_setup_or_upgrade(monkeypatch, tmp_path):
    from config import Config

    database = tmp_path / 'recordings.db'
    with sqlite3.connect(database) as connection:
        connection.execute('CREATE TABLE recordings (id INTEGER PRIMARY KEY)')
    monkeypatch.setattr(Config, 'get_recordings_db_path', lambda: database)

    cloud_device_events._write_cloud_event_batch([('AABBCCDDEEFF', 'ping', None, 'now')])
    assert cloud_device_events.list_cloud_events_for_mac('AABBCCDDEEFF') == []
    with sqlite3.connect(database) as connection:
        assert connection.execute('PRAGMA table_info(cloud_device_events)').fetchall() == []


def test_events_bootstraps_device_and_returns_token(
    initialized_settings_manager, recording_store
):
    manager = initialized_settings_manager
    manager.save_group(
        {
            "name": "Default",
            "description": "Default device group",
            "is_default": True,
            "permissions": [],
        }
    )

    from app import create_app

    client = create_app().test_client()
    response = client.post(
        "/api/events",
        json={
            "mac_address": "E0:8C:FE:64:0C:14",
            "event_type": " PING ",
            "event_data": {"sequence": 1},
        },
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["message"] == "Event received"
    assert body.get("token")

    event = _wait_for_event("E08CFE640C14", "ping")
    cloud_device_events.shutdown_cloud_event_writer()
    assert event is not None
    assert event["payload"] == {"sequence": 1}


@pytest.fixture
def device_upload_api(initialized_settings_manager, recording_store, monkeypatch):
    from app import create_app
    from app.routes import device_routes

    manager = initialized_settings_manager
    mac = "AABBCCDDEEFF"
    manager.save_group({"name": "Default", "is_default": True, "permissions": []})
    channel_id = manager.save_channel({"name": "Recorder", "mac": mac})
    assert channel_id is not None
    token, _ = manager.issue_credential(
        "device",
        str(channel_id),
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    monkeypatch.setattr(device_routes, "is_s3_enabled", lambda: False)
    monkeypatch.setattr(device_routes, "get_s3_settings", lambda: {})
    audio_handler = Mock()
    audio_handler.queue_upload_for_processing.return_value = (True, None)
    monkeypatch.setattr(device_routes, "get_audio_handler", lambda: audio_handler)
    yield create_app().test_client(), {"Authorization": f"Bearer {token}"}, mac
    cloud_device_events.shutdown_cloud_event_writer()


def _test_wav():
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 1600)
    audio.seek(0)
    return audio, "test.wav"


@pytest.mark.parametrize('source', ['standalone', 'upload'])
def test_device_events_apply_the_same_states_from_either_source(device_upload_api, source):
    from app.services.channel_state import get_channel_visual_state

    client, headers, mac = device_upload_api
    for event_type, expected_state in [('record_begin', 'recording'), ('ping', 'recording'), ('offline', 'offline')]:
        event = {'event_type': event_type}
        if source == 'standalone':
            response = client.post('/api/events', headers=headers, json={**event, 'mac_address': mac})
        else:
            response = client.post('/api/audio/upload', headers=headers, data={
                'audio_file': _test_wav(), 'events': json.dumps([event]),
            })
        assert response.status_code == 200
        assert get_channel_visual_state(mac) == expected_state

    assert _wait_for_event(mac, 'offline') is not None
    assert [event['event_type'] for event in cloud_device_events.list_cloud_events_for_mac(mac)] == [
        'offline', 'ping', 'record_begin',
    ]


def test_audio_upload_saves_events_in_order_after_saving_audio(device_upload_api):
    from app.services.channel_state import get_channel_visual_state

    client, headers, mac = device_upload_api
    events = [
        {"event_type": "record_begin", "event_data": {"sequence": 1}},
        {"event_type": "unknown"},
        {"event_type": " WARNING ", "event_data": {"message": "x" * 61000}},
        {"event_type": "offline"},
        *([None] * 96),
        {"event_type": "online"},
    ]
    response = client.post(
        "/api/audio/upload",
        headers=headers,
        data={"audio_file": _test_wav(), "events": json.dumps(events)},
    )

    assert response.status_code == 200
    assert response.json["recording_id"]
    assert response.json["events"] == {"accepted": 3, "skipped": 97, "dropped": 1}
    assert get_channel_visual_state(mac) == "offline"
    assert _wait_for_event(mac, "offline") is not None
    saved = cloud_device_events.list_cloud_events_for_mac(mac)
    assert [event["event_type"] for event in saved] == ["offline", "warning", "record_begin"]
    assert saved[1]["payload"]["truncated"] is True
    assert saved[2]["payload"] == {"sequence": 1}


def test_audio_upload_ignores_events_if_audio_cannot_be_saved(device_upload_api, monkeypatch):
    from app.routes import device_routes

    client, headers, mac = device_upload_api

    def fail_to_save(*args):
        raise OSError("Recording storage unavailable")

    monkeypatch.setattr(device_routes, "connect_sqlite", fail_to_save)
    response = client.post(
        "/api/audio/upload",
        headers=headers,
        data={"audio_file": _test_wav(), "events": '[{"event_type":"ping"}]'},
    )

    assert response.status_code == 500
    assert response.json == {"error": "Audio could not be saved"}
    cloud_device_events.shutdown_cloud_event_writer()
    assert cloud_device_events.list_cloud_events_for_mac(mac) == []
