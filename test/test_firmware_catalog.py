from hashlib import sha256
from io import BytesIO
import json
import sqlite3

import pytest


def test_firmware_catalog_round_trip_and_device_matching(admin_auth, monkeypatch, tmp_path):
    from app import create_app
    from app.routes import recorder_routes
    from app.services import firmware_device_service

    monkeypatch.setattr(recorder_routes, 'FIRMWARE_STORAGE_DIR', tmp_path)
    monkeypatch.setattr(firmware_device_service, '_REPO_FIRMWARE_DIR', tmp_path)
    client = create_app().test_client()
    catalog_url = '/api/recorders/firmware'

    def upload(**metadata):
        files = ('bootloader.bin', 'partitions.bin', 'firmware.bin')
        return client.post(catalog_url, headers=admin_auth, data={
            **metadata,
            **{name: (BytesIO(b'test'), name) for name in files},
        })

    response = upload(name='Beta', version=' 2.1.0 ', device_type=' Recorder Pro ')
    assert response.status_code == 200
    firmware_id = response.json['firmware_id']
    assert upload(name='Legacy 1.0.0').status_code == 200

    response = client.put(f'{catalog_url}/{firmware_id}', headers=admin_auth, json={
        'name': 'Beta renamed', 'description': 'Release notes',
    })
    assert response.status_code == 200
    assert (response.json['version'], response.json['device_type']) == ('2.1.0', 'Recorder Pro')

    response = client.put(f'{catalog_url}/{firmware_id}', headers=admin_auth, json={
        'name': 'Beta renamed', 'version': ' 2.2.0 ', 'device_type': ' Recorder Plus ',
    })
    assert response.status_code == 200
    catalog = client.get(catalog_url, headers=admin_auth).json['firmwares']
    saved = {entry['id']: entry for entry in catalog}
    assert saved[firmware_id]['version'] == '2.2.0'
    assert saved[firmware_id]['device_type'] == 'Recorder Plus'
    assert saved['legacy_1.0.0']['device_type'] == ''

    def check_update(**query):
        response = client.get('/api/firmware/check', headers=admin_auth,
                              query_string={'current_version': '0.0.0', **query})
        assert response.status_code == 200
        return response.json

    assert check_update()['target_version'] == '1.0.0'
    upgrade = check_update(device_type=' recorder plus ')
    assert upgrade['target_version'] == '2.2.0'
    download = client.get(upgrade['download_link'], headers=admin_auth)
    assert download.status_code == 200
    assert download.data == b'test'
    assert check_update(device_type='Recorder Pro')['upgrade_available'] is False


def _firmware_assets(device, version, *, ota_only=False):
    files = {'firmware.bin': f'{device.upper()}-v{version}'.encode()}
    if not ota_only:
        files.update({'bootloader.bin': b'boot', 'partitions.bin': b'partitions'})
    return files


def _github_releases(releases, monkeypatch, *, titles=None):
    from migrations import firmware

    requests = []
    unavailable = set()

    def download(url, *, timeout):
        requests.append(url)
        if '/releases?' in url:
            if None in unavailable:
                raise OSError('GitHub unavailable')
            return BytesIO(json.dumps([
                {'tag_name': tag, 'name': (titles or {}).get(tag), 'assets': [
                    {'name': name, 'digest': f'sha256:{sha256(data).hexdigest()}'}
                    for name, data in files.items()
                ]}
                for tag, files in releases.items()
            ]).encode())
        tag, asset = url.split('/')[-2:]
        if (tag, asset) in unavailable:
            raise OSError('download failed')
        return BytesIO(releases[tag][asset])

    monkeypatch.setattr(firmware, 'urlopen', download)
    return requests, unavailable


def test_firmware_migration_preserves_old_builds_and_adds_numbered_and_beta_releases(monkeypatch, tmp_path):
    from app.services.firmware_catalog import read_entries
    from migrations import firmware

    database = tmp_path / 'settings.db'
    firmware_root = tmp_path / 'firmware'
    firmware_root.mkdir()
    manifest = firmware_root / 'firmware.json'
    manifest.write_text(json.dumps({
        'custom': {'name': 'Custom', 'folder': 'custom'},
        'latest_echo': {'name': 'Echo', 'type': 'echo', 'version': '0.9.0'},
    }), encoding='utf-8')

    monkeypatch.setenv('GITHUB_WEB_URL', 'https://git.example')
    monkeypatch.setenv('GITHUB_API_URL', 'https://api.git.example')
    monkeypatch.setenv('GITHUB_OWNER', 'owner')
    monkeypatch.setenv('GITHUB_FIRMWARE_REPO', 'firmware')
    echo = _firmware_assets('echo', '1.0.0')
    releases = {
        'latest-echo': echo,
        'Echo_v1.0.0': echo,
        'v2.0.0_Tango': _firmware_assets('tango', '2.0.0'),
        'beta-echo': _firmware_assets('echo', '2.0.0-beta.02d', ota_only=True),
        'unrelated': _firmware_assets('echo', '9.0.0'),
    }
    requests, unavailable = _github_releases(releases, monkeypatch)
    firmware.initialize_firmware_catalog(database, tmp_path)
    imported = read_entries(database)

    assert firmware.sync_latest_firmware(database, tmp_path) == 3
    catalog = read_entries(database)
    assert {row['id']: row for row in catalog.values() if row['id'] in imported} == imported
    builds = {(row['device_type'], row['version']): row
              for key, row in catalog.items() if key not in imported}
    assert set(builds) == {('echo', '1.0.0'), ('tango', '2.0.0'), ('echo', '2.0.0-beta.02d')}
    for (device, version), entry in builds.items():
        stored = firmware_root / entry['folder']
        expected = _firmware_assets(device, version, ota_only=version.endswith('beta.02d'))
        assert {file.name: file.read_bytes() for file in stored.iterdir()} == expected
    listing_url = 'https://api.git.example/repos/owner/firmware/releases?per_page=100&page=1'
    assert requests[0] == listing_url
    assert all('/latest-echo/' not in url for url in requests)

    requests.clear()
    manifest.write_text('{"stale": {}}', encoding='utf-8')
    assert firmware.sync_latest_firmware(database, tmp_path) == 0
    assert requests == [listing_url]
    assert read_entries(database) == catalog

    del releases['Echo_v1.0.0']
    releases['latest-echo'] = _firmware_assets('echo', '2.1.0')
    unavailable.add(('latest-echo', 'partitions.bin'))
    with pytest.raises(OSError, match='latest-echo/partitions.bin'):
        firmware.sync_latest_firmware(database, tmp_path)
    assert read_entries(database) == catalog

    unavailable.clear()
    assert firmware.sync_latest_firmware(database, tmp_path) == 1
    refreshed = read_entries(database)
    assert {key: refreshed[key] for key in catalog} == catalog
    assert any(row['version'] == '2.1.0' for row in refreshed.values())
    assert (firmware_root / builds[('echo', '1.0.0')]['folder'] / 'firmware.bin').is_file()

    releases['latest-echo'] = _firmware_assets('echo', '2.2.0')
    assert firmware.sync_latest_firmware(database, tmp_path) == 1
    moved = read_entries(database)
    assert moved['latest-echo'] == refreshed['latest-echo']
    new_id, = moved.keys() - refreshed.keys()
    assert new_id.startswith('latest-echo@')
    assert moved[new_id]['version'] == '2.2.0'
    assert firmware.sync_latest_firmware(database, tmp_path) == 0


def test_sync_uses_the_published_title_and_tag_without_replacing_the_build(monkeypatch, tmp_path):
    from app.services.firmware_catalog import read_entries
    from migrations import firmware

    database = tmp_path / 'settings.db'
    tag = 'v2.0.0-beta.01_Echo'
    assets = _firmware_assets('echo', '2.0.0-beta.01', ota_only=True)
    requests, _ = _github_releases({'beta-echo': assets, tag: assets}, monkeypatch, titles={
        'beta-echo': 'Echo beta channel', tag: 'Echo v2 beta 01',
    })
    relative_folder = firmware._bundle_folder('echo', {name: sha256(data).digest() for name, data in assets.items()})
    folder = tmp_path / 'firmware' / relative_folder
    folder.mkdir(parents=True)
    for name, data in assets.items():
        (folder / name).write_bytes(data)

    firmware.initialize_firmware_catalog(database, tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute('INSERT INTO firmware_catalog VALUES (?, ?, ?, ?, ?, ?, ?)', (
            'old-id', 'Echo', '2.0.0-beta.01', 'echo', 'My notes', relative_folder, '2026-08-28',
        ))

    assert firmware.sync_latest_firmware(database, tmp_path) == 0
    catalog = read_entries(database)
    assert catalog == {tag: {
        'id': tag, 'name': 'Echo v2 beta 01',
        'version': '2.0.0-beta.01', 'device_type': 'echo', 'description': 'My notes',
        'folder': relative_folder, 'created_at': '2026-08-28',
    }}
    assert len(requests) == 1
    assert (folder / 'firmware.bin').read_bytes() == assets['firmware.bin']


def test_check_firmware_downloads_releases_and_returns_updated_catalog(admin_auth, monkeypatch, tmp_path):
    from app import create_app
    from app.routes import recorder_routes

    monkeypatch.setattr(recorder_routes, 'DATA_ROOT', tmp_path)
    monkeypatch.setattr(recorder_routes, 'FIRMWARE_STORAGE_DIR', tmp_path / 'firmware')
    requests, unavailable = _github_releases({
        'latest-echo': _firmware_assets('echo', '2.0.0'),
        'latest-tango': _firmware_assets('tango', '2.0.0'),
    }, monkeypatch, titles={'latest-echo': 'Latest Echo on GitHub'})
    client = create_app().test_client()
    check_url = '/api/recorders/firmware/check'

    assert client.post(check_url).status_code == 401
    assert not requests

    with recorder_routes._firmware_sync_lock:
        assert client.post(check_url, headers=admin_auth).status_code == 409
    assert not requests

    response = client.post(check_url, headers=admin_auth)
    assert response.status_code == 200
    assert response.json['updated_count'] == 2
    assert len(requests) == 7
    catalog = response.json['firmwares']
    assert {(entry['device_type'], entry['version']) for entry in catalog} == {
        ('echo', '2.0.0'), ('tango', '2.0.0'),
    }
    assert all(all(entry['files'].values()) for entry in catalog)
    assert {(entry['name'], entry['id']) for entry in catalog} == {
        ('Latest Echo on GitHub', 'latest-echo'), ('latest-tango', 'latest-tango'),
    }
    assert client.post(check_url, headers=admin_auth).json['updated_count'] == 0

    unavailable.add(None)
    response = client.post(check_url, headers=admin_auth)
    assert response.status_code == 502
    assert client.get('/api/recorders/firmware', headers=admin_auth).json['firmwares'] == catalog
