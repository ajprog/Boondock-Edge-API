from datetime import datetime, timezone
from unittest.mock import Mock, call

import pytest

from app.services import recorder_monitor as monitor


@pytest.mark.parametrize('identity', [
    {'ty': 'info', 'ms': 'INIT', 'fw': 'TANGO-2026-05-09', 'mc': 'E08CFE640DB4'},
    {'status': 'ok', 'config': {'fw': 'TANGO-2026-05-09', 'mac': 'E08CFE640DB4'}},
])
def test_legacy_serial_identity_is_available_to_the_dashboard(monkeypatch, identity):
    monkeypatch.setattr(monitor, '_parsed_config_data', {})
    monkeypatch.setattr(monitor, '_error_logs', {})
    port = '/dev/ttyUSB2'
    timestamp = datetime(2026, 12, 11, tzinfo=timezone.utc)

    monitor._process_parsed_message(port, {'ty': 'config', 'ss': 'Example SSID'}, timestamp)
    monitor._process_parsed_message(port, identity, timestamp)
    config = monitor.get_all_parsed_data(port)['config']['data']
    assert config['fw'] == 'TANGO-2026-05-09'
    assert config['mc'] == 'E08CFE640DB4'
    assert config['ss'] == 'Example SSID'


def test_usb_polls_for_identity_until_firmware_is_known(monkeypatch):
    monkeypatch.setattr(monitor, '_last_health_poll', {})
    monkeypatch.setattr(monitor, '_parsed_config_data', {})
    clock = Mock(return_value=100)
    monkeypatch.setattr(monitor.time, 'time', clock)
    port = '/dev/ttyUSB2'
    serial = Mock(is_open=True)

    monitor._maybe_request_health(port, serial)
    assert serial.write.call_args_list == [call(b'CONFIG ?\r\n'), call(b'HEALTH ?\r\n')]
    serial.reset_mock()
    monitor._maybe_request_health(port, serial)
    serial.write.assert_not_called()

    clock.return_value = 160
    monitor._maybe_request_health(port, serial)
    assert serial.write.call_args_list == [call(b'CONFIG ?\r\n'), call(b'HEALTH ?\r\n')]

    monitor._parsed_config_data[port] = {'data': {'fw': 'TANGO-2026-05-09'}}
    serial.reset_mock()
    clock.return_value = 220
    monitor._maybe_request_health(port, serial)
    serial.write.assert_called_once_with(b'HEALTH ?\r\n')
