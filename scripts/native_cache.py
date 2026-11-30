"""Native cache（原生编译缓存）：显式维护，保留热增量，重置仅接受固定配置。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.workspace_assets import guarded, policy, write_record
from voice_terminal.local_files import remove_tree

PRODUCT = '.local/build/desktop/product'
LEGACY = ('.local/build/desktop/audit-test', 'apps/desktop/target')
CACHE_TAG = 'Signature: 8a477f597d28d172789f06886806bc55'


def snapshot(path: Path) -> dict:
    """不穿透链接；目录内容身份用于执行删除前再次核对。"""
    pending = [path]
    entries = []
    size = files = 0
    latest = 0.0
    while pending:
        current = pending.pop()
        info = current.lstat()
        relative = current.relative_to(path).as_posix()
        entries.append((relative, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino))
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            continue
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(current) as children:
                pending.extend(Path(child.path) for child in children)
        elif stat.S_ISREG(info.st_mode):
            size += info.st_size
            files += 1
            latest = max(latest, info.st_mtime)
        else:
            raise ValueError('缓存含有未识别的特殊文件：' + str(current))
    fingerprint = hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest()
    return {'bytes': size, 'files': files, 'latest_mtime': latest, 'fingerprint': fingerprint}


def cache_root(root: Path, relative: str) -> Path:
    path = guarded(root, relative)
    if path.exists():
        tag = guarded(root, relative + '/CACHEDIR.TAG')
        if not tag.is_file() or not tag.read_text(encoding='utf-8').startswith(CACHE_TAG + '\n'):
            raise ValueError('缺少有效 Cargo（原生包管理器）缓存标记，保留原件：' + relative)
    return path


def plan(root: Path = ROOT, *, reset_profiles=(), include_legacy=False, now=None) -> dict:
    if any(name not in {'debug', 'release'} for name in reset_profiles):
        raise ValueError('只允许重置 debug（调试）或 release（正式优化）缓存')
    now = time.time() if now is None else now
    limits = policy(root)['native_cache']
    result = {'candidates': [], 'retained': [], 'skipped': []}
    base = cache_root(root, PRODUCT)

    def item(relative, reason):
        path = guarded(root, relative)
        return {'path': relative, 'reason': reason, **snapshot(path)}

    if reset_profiles:
        for name in dict.fromkeys(reset_profiles):
            relative = PRODUCT + '/' + name
            if guarded(root, relative).exists():
                result['candidates'].append(item(relative, '显式重置旧构建配置；后续重建当前热缓存'))
    elif base.exists():
        incremental = guarded(root, PRODUCT + '/debug/incremental')
        groups = {}
        if incremental.exists():
            for child in incremental.iterdir():
                relative = child.relative_to(root).as_posix()
                try:
                    guarded(root, relative)
                    match = re.fullmatch(r'([A-Za-z_][A-Za-z_0-9]*)-[a-z0-9]+', child.name)
                    if not child.is_dir() or not match:
                        raise ValueError('未知增量目录，保留原件')
                    # 不同依赖的构建脚本都叫 build_script_build，不能当成同一目标的旧配置。
                    family = child.name if match[1] == 'build_script_build' else match[1]
                    groups.setdefault(family, []).append(item(relative, '旧增量编译配置'))
                except (OSError, ValueError) as error:
                    result['skipped'].append({'path': relative, 'reason': str(error)})
        protected = set()
        for group in groups.values():
            group.sort(key=lambda row: (row['latest_mtime'], row['path']), reverse=True)
            for index, row in enumerate(group):
                if index == 0:
                    protected.add(row['path'])
                expired = now - row['latest_mtime'] > limits['max_incremental_age_days'] * 86400
                if index and (index >= limits['keep_incremental_per_target'] or expired):
                    result['candidates'].append(row)
                else:
                    result['retained'].append(row)
        total = sum(row['bytes'] for row in result['retained'])
        for row in sorted(result['retained'], key=lambda row: row['latest_mtime']):
            if total <= limits['max_incremental_bytes']:
                break
            if row['path'] not in protected:
                row['reason'] = '增量缓存超过维护预算，回收较旧配置'
                result['retained'].remove(row)
                result['candidates'].append(row)
                total -= row['bytes']
        result['hot_cache_over_budget'] = total > limits['max_incremental_bytes']
    if include_legacy:
        for relative in LEGACY:
            if cache_root(root, relative).exists():
                result['candidates'].append(item(relative, '已核对的额外原生构建缓存'))
    return result


def apply_plan(root: Path, result: dict) -> list[dict]:
    """只接收重新盘点的固定缓存范围；内容变化即停止，不使用宽泛父目录。"""
    allowed_roots = [PRODUCT + '/debug', PRODUCT + '/release', *LEGACY]
    prefix = PRODUCT + '/debug/incremental/'
    # 先复核整个计划，避免在错误范围的候选出现前已经执行部分删除。
    for row in result['candidates']:
        relative = row['path']
        incremental_child = relative.startswith(prefix) and re.fullmatch(
            r'[A-Za-z_][A-Za-z_0-9]*-[a-z0-9]+', relative[len(prefix):])
        if relative not in allowed_roots and not incremental_child:
            raise ValueError('拒绝回收非固定原生缓存路径：' + relative)
        path = guarded(root, relative)
        if snapshot(path)['fingerprint'] != row['fingerprint']:
            raise ValueError('缓存内容在盘点后发生变化，停止回收：' + relative)
    removed = []
    for row in result['candidates']:
        path = guarded(root, row['path'])
        if snapshot(path)['fingerprint'] != row['fingerprint']:
            raise ValueError('缓存内容在执行前发生变化，停止回收：' + row['path'])
        print('回收原生缓存：' + row['path'], flush=True)
        remove_tree(path, root)
        removed.append(row)
    return removed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='实际执行；默认只读预览')
    parser.add_argument('--reset-profile', action='append', default=[], choices=['debug', 'release'], help='重置指定旧配置，随后需要重建')
    parser.add_argument('--include-legacy', action='store_true', help='纳入两处固定的额外构建输出')
    args = parser.parse_args()
    free = shutil.disk_usage(ROOT).free
    result = plan(reset_profiles=args.reset_profile, include_legacy=args.include_legacy)
    result['removed'] = apply_plan(ROOT, result) if args.apply else []
    result['disk_free_change_bytes'] = shutil.disk_usage(ROOT).free - free
    result['fields'] = {'candidates': '符合显式维护范围和保留规则的候选', 'retained': '保留的热增量缓存',
                        'skipped': '未知或无法核对的目录', 'removed': '本次实际回收项', 'path': '工程内具体缓存路径',
                        'reason': '回收或保留原因', 'bytes': '逻辑文件字节，硬链接可能重复计数', 'files': '普通文件路径数',
                        'latest_mtime': '目录内最近文件修改时间戳', 'fingerprint': '盘点时目录内容属性摘要',
                        'hot_cache_over_budget': '保留最新热缓存后是否仍超过维护预算；不会删除每种目标最后一组',
                        'disk_free_change_bytes': '维护期间D盘空闲字节变化，可能含其它进程的写入影响'}
    write_record(ROOT, '.local/cache/reports/native-cache-maintenance-latest.json', result)
    print(json.dumps({'候选数': len(result['candidates']), '实际回收数': len(result['removed']),
                      '保留增量目录数': len(result['retained']), '跳过项': result['skipped'],
                      'D盘空闲增加GB': round(result['disk_free_change_bytes'] / 1e9, 3)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
