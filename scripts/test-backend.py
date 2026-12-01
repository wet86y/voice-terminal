"""Tests（后端测试）：复用正式解释器，只加载独立的轻量测试工具。"""
from pathlib import Path
import json
import sys
import os
import tempfile
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'pyproject.toml').is_file())
sys.path[:0] = [str(ROOT), str(ROOT / '.local/tools/testing')]
import subprocess
from scripts.workspace_assets import ManagedRun, guarded, task_folder, write_record, maintenance_warning

LATEST = '.local/cache/reports/backend-suite-latest.json'


def wrapper_arguments(arguments):
    """仅消费本入口参数，其余参数及其顺序原样交给 pytest。"""
    forwarded = []
    full_output = rerun_failed = False
    report_path = LATEST
    items = iter(arguments)
    for argument in items:
        if argument == '--':
            forwarded.extend([argument, *items])
            break
        if argument == '--full-output':
            full_output = True
        elif argument == '--rerun-failed':
            rerun_failed = True
        elif argument == '--report-file':
            report_path = next(items, None)
            if not report_path or report_path.startswith('-'):
                raise ValueError('--report-file 需要一个工作区内的 JSON 文件路径。')
        else:
            forwarded.append(argument)
    if rerun_failed:
        if forwarded:
            raise ValueError('--rerun-failed 仅复查报告中的失败节点，不与其他 pytest 选择参数组合。')
        previous = json.loads(guarded(ROOT, report_path).read_text(encoding='utf-8'))
        failed = previous.get('failed_nodeids', [])
        collection_errors = previous.get('collection_errors', [])
        if collection_errors:
            details = [row for row in previous.get('failures', []) if row.get('phase') == 'collect']
            reason = '\n'.join(f"{row['file']}:{row.get('line') or ''} {row['message']}" for row in details[:3])
            files = ', '.join(collection_errors[:3])
            raise ValueError(f'上一轮在收集阶段失败：{files}。\n{reason}\n'
                             '请修复收集错误后显式选择上述文件复跑；未启动测试，也未回落到全量。')
        if not failed:
            raise ValueError('上一份报告没有可复查的失败节点；未启动测试，也未回落到全量。')
        forwarded = ['-q', *failed]
    return forwarded, full_output or any(arg in {'-h', '--help', '--version'} for arg in forwarded), report_path, rerun_failed


def run_parent(arguments, run, *, full_output=False, report_path=LATEST, rerun_failed=False):
    started = time.time()
    clock = time.perf_counter()
    output_path = run.path / 'pytest.log'
    print(f'后端源码测试 {run.path.name}：运行中；完整输出保存到结果文件。', flush=True)
    # 先在独占现场收集；摘要与完整日志一起原子发布，平行运行不会拼接或错配。
    with output_path.open('w', encoding='utf-8') as output:
        child = subprocess.Popen(
            [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--child', *arguments],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace',
        )
        for line in child.stdout:
            output.write(line)
            if full_output:
                sys.stdout.write(line)
                sys.stdout.flush()
        code = child.wait()
    feedback = run.path / 'pytest-result.json'
    try:
        result = json.loads(feedback.read_text(encoding='utf-8')) if feedback.is_file() else {}
    except (OSError, ValueError) as error:
        result = {'feedback_error': str(error)}
    result.update(schema=1, run_id=run.path.name, arguments=arguments,
                  scope='previous_failed_nodes' if rerun_failed else 'pytest_selection',
                  started_at=started, seconds=round(time.perf_counter() - clock, 4),
                  exit_code=code, output=output_path.read_text(encoding='utf-8'))
    evidence = guarded(ROOT, report_path)
    try:
        write_record(ROOT, report_path, result)
    except (OSError, ValueError) as error:
        maintenance_warning(error)
        # 报告未能落盘时保留已有现场，不能把唯一完整输出随成功现场一起回收。
        run.record['keep_success'] = True
        evidence = output_path
    counts = result.get('counts', {})
    selection = result.get('selection') or arguments
    print('范围：' + ', '.join(selection[:3]) + (' …（其余见结果文件）' if len(selection) > 3 else ''))
    if result.get('collect_only'):
        print('模式：仅收集用例，未执行测试。')
    print(f"结果 {run.path.name}：exit={code}，collected={result.get('collected', 0)}，"
          f"passed={counts.get('passed', 0)}，failed={counts.get('failed', 0)}，"
          f"skipped={counts.get('skipped', 0)}，xfailed={counts.get('xfailed', 0)}，"
          f"xpassed={counts.get('xpassed', 0)}，{result['seconds']:.2f}s")
    if rerun_failed:
        print('范围：仅复查上一份报告的失败节点；不代表原范围或全量通过。')
    if result.get('collection_errors'):
        print('收集错误：' + ', '.join(result['collection_errors'][:10]))
    for failure in result.get('failures', [])[:3]:
        print(f"失败原因 [{failure['phase']}] {failure['file']}:{failure.get('line') or ''} "
              f"{failure['nodeid']}\n{failure['message']}")
    for node in result.get('failed_nodeids', [])[:10]:
        print('失败：' + node)
    if len(result.get('failed_nodeids', [])) > 10:
        print('其余失败节点见完整结果。')
    for row in result.get('slow', []):
        phases = row.get('phases', {})
        print(f"慢用例：{row['seconds']:.3f}s "
              f"(setup={phases.get('setup', 0):.3f}s call={phases.get('call', 0):.3f}s "
              f"teardown={phases.get('teardown', 0):.3f}s) {row['nodeid']}")
    print(f'完整结果（含 pytest 原始输出）：{evidence}')
    if not feedback.is_file():
        print('pytest 未生成用例反馈；计数不可用，详情见完整结果，不能将其视为零失败通过。')
    if result.get('feedback_error'):
        print('用例反馈无法读取：' + result['feedback_error'])
    run.finish(code)
    return code

if __name__ == '__main__':
    is_child = '--child' in sys.argv
    if not is_child:
        try:
            if any(arg in {'-h', '--help'} for arg in sys.argv[1:]):
                print('后端入口选项：--full-output 同时打印完整 pytest 输出；'
                      '--report-file <工作区内路径> 指定原子 JSON 结果；'
                      '--rerun-failed 仅复查上一份报告的失败节点（不与 pytest 参数组合）。')
            arguments, full_output, report_path, rerun_failed = wrapper_arguments(sys.argv[1:])
            guarded(ROOT, report_path)
        except (OSError, ValueError, TypeError) as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(2)
        if any(arg in {'-h', '--help', '--version'} for arg in arguments):
            # 帮助及版本查询不创建测试现场，也不覆盖上一轮失败反馈。
            import pytest
            raise SystemExit(pytest.main(arguments))
    # 每轮独占临时根目录；子进程沿用父进程分配的路径，避免并行会话互相清理数据库。
    inherited_run = os.environ.get('VOICE_BACKEND_TEST_RUN_DIR') if is_child else None
    if is_child and not inherited_run:
        raise ValueError('内部测试子入口需要父任务登记目录。')
    run = None if inherited_run else ManagedRun('backend-suite', ROOT)
    run_directory = guarded(ROOT, inherited_run) if inherited_run else run.path
    if run_directory.parent != ROOT / '.local/tmp/tasks' / task_folder('backend-suite'):
        raise ValueError('后端测试临时目录必须是已登记任务的独立子目录。')
    os.environ['VOICE_BACKEND_TEST_RUN_DIR'] = str(run_directory)
    scratch = run_directory / 's'
    scratch.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(scratch)
    os.environ.update(TEMP=str(scratch), TMP=str(scratch))
    # TIKTOKEN_CACHE_DIR（分词器缓存目录）持久留在可回收缓存，避免每轮测试重复下载。
    os.environ.setdefault('TIKTOKEN_CACHE_DIR', str(ROOT / '.local/cache/tiktoken'))
    temporary = run_directory / 'p'
    if is_child:
        import pytest
        from scripts.backend_test_reporter import BackendTestReporter
        reporter = BackendTestReporter()
        code = pytest.main(['--basetemp', str(temporary), '-o', f'cache_dir={run_directory / "cache"}',
                            *[a for a in sys.argv[1:] if a != '--child']], plugins=[reporter])
        try:
            (run_directory / 'pytest-result.json').write_text(json.dumps(reporter.result(), ensure_ascii=False), encoding='utf-8')
        except OSError as error:
            maintenance_warning(error)
        raise SystemExit(code)
    # 子进程真实退出后再回收，确保数据库、模型映射等句柄均已释放。
    raise SystemExit(run_parent(arguments, run, full_output=full_output,
                                report_path=report_path, rerun_failed=rerun_failed))
