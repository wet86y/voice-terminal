"""原生缓存维护：热缓存保留、删除边界、目录联接和执行前变更保护。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from scripts import native_cache as cache

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def workspace(tmp_path):
    config = tmp_path / 'config'
    config.mkdir()
    (config / 'development-assets.json').write_bytes((ROOT / 'config/development-assets.json').read_bytes())
    base = tmp_path / cache.PRODUCT
    base.mkdir(parents=True)
    (base / 'CACHEDIR.TAG').write_text(cache.CACHE_TAG + '\n')
    return tmp_path


def unit(root, name, *, age=0, size=10):
    path = root / cache.PRODUCT / 'debug/incremental' / name
    path.mkdir(parents=True)
    output = path / 'part.o'
    output.write_bytes(b'x' * size)
    modified = time.time() - age * 86400
    os.utime(output, (modified, modified))
    return path


def test_preview_preserves_files_and_keeps_three_recent_variants(workspace):
    paths = [unit(workspace, f'common-{i}', age=i) for i in range(5)]
    result = cache.plan(workspace)
    assert {Path(row['path']).name for row in result['retained']} == {'common-0', 'common-1', 'common-2'}
    assert {Path(row['path']).name for row in result['candidates']} == {'common-3', 'common-4'}
    assert all(path.exists() for path in paths)
    cache.apply_plan(workspace, result)
    assert all(path.exists() for path in paths[:3])
    assert not any(path.exists() for path in paths[3:])


def test_expired_last_hot_variant_is_always_retained(workspace):
    hot = unit(workspace, 'desktop-a', age=20)
    old = unit(workspace, 'desktop-b', age=21)
    result = cache.plan(workspace)
    cache.apply_plan(workspace, result)
    assert hot.exists() and not old.exists()


def test_build_scripts_from_distinct_dependencies_are_not_grouped_as_old_variants(workspace):
    paths = [unit(workspace, f'build_script_build-{i}', age=20 + i) for i in range(5)]
    result = cache.plan(workspace)
    assert not result['candidates']
    assert len(result['retained']) == 5
    assert all(path.exists() for path in paths)


def test_budget_removes_old_variants_but_reports_oversized_hot_cache(workspace):
    config = workspace / 'config/development-assets.json'
    value = json.loads(config.read_text(encoding='utf-8'))
    value['native_cache']['max_incremental_bytes'] = 15
    config.write_text(json.dumps(value))
    hot = unit(workspace, 'common-a', size=20)
    old = unit(workspace, 'common-b', age=1, size=20)
    other_hot = unit(workspace, 'desktop-c', size=20)
    result = cache.plan(workspace)
    assert result['hot_cache_over_budget']
    cache.apply_plan(workspace, result)
    assert hot.exists() and other_hot.exists() and not old.exists()


def test_changes_in_any_candidate_prevent_the_entire_plan(workspace):
    unit(workspace, 'common-a')
    first = unit(workspace, 'common-b', age=20)
    second = unit(workspace, 'common-c', age=21)
    result = cache.plan(workspace)
    (second / 'new.o').write_bytes(b'new compilation')
    with pytest.raises(ValueError, match='内容在盘点后发生变化'):
        cache.apply_plan(workspace, result)
    assert first.exists() and second.exists()


@pytest.mark.parametrize('relative', ['.local/data', '.local/build/desktop/product',
    cache.PRODUCT + '/debug/incremental/..\\..\\..\\data', '../outside'])
def test_forged_cleanup_scope_is_rejected(workspace, relative):
    with pytest.raises(ValueError, match='非固定原生缓存路径'):
        cache.apply_plan(workspace, {'candidates': [{'path': relative}]})


def junction(link, target):
    if os.name == 'nt':
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True)
        if result.returncode:
            pytest.skip('当前设备无法建立测试目录联接')
    else:
        link.symlink_to(target, target_is_directory=True)


def test_deletion_does_not_follow_nested_directory_junction(workspace, tmp_path):
    unit(workspace, 'common-a')
    stale = unit(workspace, 'common-b', age=20)
    outside = tmp_path / 'protected'
    outside.mkdir()
    (outside / 'keep').write_bytes(b'user data')
    junction(stale / 'linked', outside)
    result = cache.plan(workspace)
    cache.apply_plan(workspace, result)
    assert not stale.exists()
    assert (outside / 'keep').read_bytes() == b'user data'


def test_cache_root_junction_is_rejected_before_traversal(workspace, tmp_path):
    outside = tmp_path / 'outside-cache'
    outside.mkdir()
    (workspace / 'apps/desktop').mkdir(parents=True, exist_ok=True)
    junction(workspace / 'apps/desktop/target', outside)
    with pytest.raises(ValueError, match='重解析点'):
        cache.plan(workspace, include_legacy=True)
    assert outside.exists()


def test_reset_is_explicit_and_requires_valid_cache_identity(workspace):
    hot = unit(workspace, 'common-a')
    persistent = workspace / '.local/data/keep'
    persistent.parent.mkdir(parents=True)
    persistent.write_text('keep')
    result = cache.plan(workspace, reset_profiles=['debug'])
    assert [row['path'] for row in result['candidates']] == [cache.PRODUCT + '/debug']
    cache.apply_plan(workspace, result)
    assert not hot.exists() and persistent.read_text() == 'keep'
    (workspace / cache.PRODUCT / 'CACHEDIR.TAG').write_text('unknown')
    with pytest.raises(ValueError, match='缓存标记'):
        cache.plan(workspace)


@pytest.mark.skipif(not shutil.which('powershell'), reason='需要Windows PowerShell（系统脚本宿主）')
def test_static_runtime_flag_is_idempotent_and_other_options_survive():
    script = ROOT / 'scripts/desktop-pipeline.ps1'
    code = f"""$ErrorActionPreference='Stop'
    foreach ($Name in @('maintain-native-cache.ps1','test-native.ps1')) {{
      $Tokens=$null;$ParseErrors=$null
      $null=[Management.Automation.Language.Parser]::ParseFile((Join-Path '{ROOT / 'scripts'}' $Name),[ref]$Tokens,[ref]$ParseErrors)
      if ($ParseErrors.Count) {{throw ($ParseErrors | Out-String)}}
    }}
    . '{script}'
    $Values=@('', '-C target-feature=+crt-static -C target-feature=+crt-static', '-Ctarget-feature=+crt-static --codegen=target-feature=+crt-static', '-C link-arg=\"with spaces\" -C target-feature=+crt-static')
    @($Values | ForEach-Object {{$Once=Get-DesktopRustFlags $_; if ((Get-DesktopRustFlags $Once) -ne $Once) {{throw 'not idempotent'}}; $Once}}) | ConvertTo-Json -Compress
    """
    result = subprocess.run(['powershell', '-NoProfile', '-Command', code], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
    values = json.loads(result.stdout)
    assert values[:3] == ['-C target-feature=+crt-static'] * 3
    assert values[3] == '-C link-arg="with spaces" -C target-feature=+crt-static'


@pytest.mark.skipif(not shutil.which('powershell'), reason='需要Windows PowerShell（系统脚本宿主）')
@pytest.mark.parametrize('compiler', [True, False])
def test_maintenance_entry_refuses_active_compiler_or_cache_program(tmp_path, compiler):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (tmp_path / 'pyproject.toml').touch()
    for name in ['maintain-native-cache.ps1', 'desktop-pipeline.ps1', 'local-context.ps1']:
        shutil.copyfile(ROOT / 'scripts' / name, scripts / name)
    output = tmp_path / cache.PRODUCT / 'debug/keep'
    output.parent.mkdir(parents=True)
    output.write_text('active artifact')
    name = 'cargo.exe' if compiler else 'test-program.exe'
    executable = 'C:\\unrelated\\cargo.exe' if compiler else str(output.with_name('test-program.exe'))
    code = f"""function Get-CimInstance {{[pscustomobject]@{{Name='{name}';ProcessId=12345;ExecutablePath='{executable}'}}}}
    & '{scripts / 'maintain-native-cache.ps1'}' -Apply
    """
    result = subprocess.run(['powershell', '-NoProfile', '-Command', code], capture_output=True, text=True, encoding='utf-8', errors='replace')
    assert result.returncode != 0
    assert name + ' PID=12345' in result.stderr
    assert output.read_text() == 'active artifact'
