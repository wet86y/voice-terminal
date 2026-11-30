"""Node environment（脚本环境）选择：系统复用、工作区绑定及迁移边界。"""
from pathlib import Path
import json
import shutil
from types import SimpleNamespace

import pytest

from voice_terminal.dsh import distribution as adapter
from voice_terminal.distribution import digest, manifest
from voice_terminal.paths import atomic_json

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / '工作区 中文与空格'
    program = root / 'app'
    lock = adapter.read_json(ROOT / 'config/dsh/node.lock.json')
    atomic_json(program / 'config/dsh/node.lock.json', lock)
    spec = adapter.target_spec(ROOT)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        identity = {'version': lock['version'], 'platform': 'win32', 'arch': 'x64'}
        return SimpleNamespace(stdout=json.dumps(identity) if '-p' in args else '11.17.0')
    monkeypatch.setattr(adapter.subprocess, 'run', run)
    monkeypatch.setattr(adapter, '_node_candidates', lambda: [])
    return root, program, spec, lock, calls


def private_runtime(root, lock):
    node = root / 'runtimes/node'
    (node / 'node_modules/npm/bin').mkdir(parents=True)
    (node / 'node.exe').write_bytes(b'fixture')
    (node / 'node_modules/npm/bin/npm-cli.js').write_bytes(b'npm')
    atomic_json(node / 'runtime.json', {'schema': 1, 'kind': 'node', 'version': lock['version'],
                                     'archive_sha256': lock['artifact']['sha256']})
    atomic_json(node / 'manifest.json', manifest(node, kind='node', build='fixture'))
    selected = {'schema': 1, 'source': 'workspace', 'path': 'runtimes/node/node.exe',
                'manifest_sha256': digest(node / 'manifest.json')}
    atomic_json(root / 'runtimes/dsh/runtime.json', {'node_environment': selected})
    return node, selected


def test_private_binding_survives_workspace_move_without_system_path(workspace, tmp_path):
    root, program, spec, lock, calls = workspace
    private_runtime(root, lock)
    moved = tmp_path / '迁移后的工作区'
    shutil.move(str(root), moved)
    node, npm = adapter.resolve_node(moved / 'app', moved, spec, require_npm=True)
    assert node == (moved / 'runtimes/node/node.exe').resolve()
    assert npm == moved / 'runtimes/node/node_modules/npm/bin/npm-cli.js'
    assert calls and all(args[0] == str(node) for args in calls)


def test_system_binding_does_not_follow_later_path_order_changes(workspace, tmp_path, monkeypatch):
    root, program, spec, _, calls = workspace
    node = tmp_path / '系统已有环境/node.exe'
    node.parent.mkdir()
    node.write_bytes(b'fixture')
    atomic_json(root / 'runtimes/dsh/runtime.json', {'node_environment': {
        'schema': 1, 'source': 'system', 'path': str(node)}})
    monkeypatch.setattr(adapter, '_node_candidates', lambda: pytest.fail('已有绑定不重新搜索系统环境'))
    assert adapter.resolve_node(program, root, spec)[0] == node.resolve()
    node.unlink()
    with pytest.raises(ValueError, match='Node.js'):
        adapter.resolve_node(program, root, spec)


@pytest.mark.parametrize('change', ['manifest', 'npm', 'path', 'version', 'directory'])
def test_private_damage_and_unsafe_binding_are_rejected(workspace, change):
    root, program, spec, lock, _ = workspace
    node, selected = private_runtime(root, lock)
    if change == 'manifest':
        selected['manifest_sha256'] = 'wrong'
    elif change == 'npm':
        (node / 'node_modules/npm/bin/npm-cli.js').unlink()
    elif change == 'path':
        selected['path'] = '../node.exe'
    elif change == 'version':
        record = adapter.read_json(node / 'runtime.json')
        record['version'] = '0.0.0'
        atomic_json(node / 'runtime.json', record)
    else:
        shutil.rmtree(node)
    atomic_json(root / 'runtimes/dsh/runtime.json', {'node_environment': selected})
    with pytest.raises((ValueError, OSError)):
        adapter.resolve_node(program, root, spec, require_npm=True)


def test_legacy_install_keeps_discovery_and_does_not_write_configuration(workspace, monkeypatch):
    root, program, spec, _, _ = workspace
    monkeypatch.setattr(adapter, 'discover_node', lambda *a, **k: (Path('legacy-node.exe'), None))
    assert adapter.resolve_node(program, root, spec)[0] == Path('legacy-node.exe')
    assert not (root / 'runtimes/dsh/runtime.json').exists()


@pytest.mark.parametrize('damage', [None, 'missing', 'binding', 'registration'])
def test_release_verification_keeps_private_node_and_dsh_consistent(workspace, damage):
    from voice_terminal.distribution import verify_install
    from voice_terminal.local_layout import default_portable
    root, program, _, lock, _ = workspace
    node, selected = private_runtime(root, lock)
    atomic_json(root / 'portable.json', default_portable())
    dsh = root / 'runtimes/dsh'
    if damage == 'binding':
        selected['manifest_sha256'] = 'wrong'
        atomic_json(dsh / 'runtime.json', {'node_environment': selected})
    atomic_json(dsh / 'manifest.json', manifest(dsh, kind='dsh', build='fixture'))
    components = [{'kind': kind, 'path': f'runtimes/{kind}', 'build': 'fixture',
                   'manifest_sha256': digest(folder / 'manifest.json')}
                  for kind, folder in [('node', node), ('dsh', dsh)]]
    if damage == 'registration':
        components = [row for row in components if row['kind'] != 'node']
    release = manifest(program, kind='app', build='fixture')
    release.update(components=components, required_components=[], optional_components=['python', 'models', 'dsh', 'webview2'])
    atomic_json(program / 'release.json', release)
    if damage == 'missing':
        shutil.rmtree(node)
    if damage:
        with pytest.raises(ValueError, match='Node.js'):
            verify_install(root)
    else:
        verify_install(root)


@pytest.mark.parametrize('version, accepted', [
    ('22.19.0', False), ('23.0.0', False), ('24.0.0', False),
    ('24.8.0', False), ('24.9.0', True), ('24.19.0', True),
    ('24.22.3', True), ('26.0.0', True),
])
def test_target_node_range_matches_rc_requirement(version, accepted):
    spec = adapter.target_spec(ROOT)
    assert adapter.node_version_matches(version, spec['node_version_range']) is accepted

def test_pinned_private_node_satisfies_target_host():
    spec = adapter.target_spec(ROOT)
    lock = adapter.read_json(ROOT / 'config/dsh/node.lock.json')
    assert adapter.node_version_matches(lock['version'], spec['node_version_range'])
