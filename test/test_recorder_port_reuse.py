import json

from app.services import recorder_monitor as monitor


def test_reused_port_discards_the_previous_recorder_telemetry(monkeypatch):
    for name in ('_last_known_mac', '_parsed_short_status', '_parsed_health_data',
                 '_parsed_config_data', '_error_logs', '_monitoring_messages',
                 '_last_channel_check_time', '_pending_config_exports', '_synchronized_config_mac'):
        monkeypatch.setattr(monitor, name, {})
    monkeypatch.setattr(monitor, '_ensure_channel_for_mac', lambda mac: None)
    monkeypatch.setattr(monitor, 'send_command_to_port', lambda port, command: False)
    monkeypatch.setattr(monitor, '_log_message', lambda port, message: None)
    port = '/dev/ttyUSB2'
    old_mac = 'E08CFE640DB4'
    current_mac = 'E08CFE643B20'
    monitor._add_message(port, json.dumps({'ty': 'short', 'mc': old_mac, 'rg': True}))
    monitor._add_message(port, json.dumps({'ty': 'config', 'mc': old_mac, 'fw': 'ECHO-2026-05-09'}))
    monitor._add_message(port, json.dumps({'status': 'ok', 'data': {'mac': current_mac, 'fw': 'TANGO-2026-05-09'}}))

    telemetry = monitor.get_all_parsed_data(port)
    assert telemetry['mac'] == current_mac
    assert telemetry['short'] is None
    assert telemetry['config']['data']['fw'] == 'TANGO-2026-05-09'
    assert len(monitor.get_messages(port=port)) == 3

    monitor.stop_monitoring_for_device(port)
    assert monitor.get_all_parsed_data(port)['mac'] is None
    assert monitor.get_all_parsed_data(port)['config'] is None
