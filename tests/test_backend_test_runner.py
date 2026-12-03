"""后端正式入口的范围、失败反馈及日志隔离，不启动产品或模型。"""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'scripts/test-backend.py'


def run_entry(report, *arguments):
    # Only this fixture directory owns the generated tests, including failed-node replays.
    # Walking other concurrent jobs' temporary directories races their normal cleanup.
    options = shlex.join(["--confcutdir", str(report.parent)])
    return subprocess.run(
        [sys.executable, '-B', '-X', 'utf8', str(ENTRY), '--report-file', str(report), *arguments],
        env={**os.environ, "PYTEST_ADDOPTS": f"{os.environ.get('PYTEST_ADDOPTS', '')} {options}"},
        cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=30,
    )


def test_collection_failure_without_line_keeps_the_original_error():
    from types import SimpleNamespace
    from scripts.backend_test_reporter import BackendTestReporter

    reporter = BackendTestReporter()
    reporter.pytest_collectreport(SimpleNamespace(
        failed=True, nodeid="tests/test_sample.py", location=("tests/test_sample.py", None, ""),
        longrepr="IndentationError: unexpected indent",
    ))
    assert reporter.collection_errors == ["tests/test_sample.py"]
    assert reporter.failures == [{"nodeid": "tests/test_sample.py", "phase": "collect",
                                 "file": "tests/test_sample.py", "line": None,
                                 "message": "IndentationError: unexpected indent"}]


def test_summary_keeps_complete_output_and_reruns_exact_failed_nodes(tmp_path):
    fixture = tmp_path / 'test_runner_example.py'
    fixture.write_text('''
import pytest

def test_pass():
    print("private-pytest-output")

def test_fail():
    assert False, "expected fixture failure " + "x" * 3000

def test_skip():
    pytest.skip("expected skip")

@pytest.mark.xfail(reason="expected xfail")
def test_xfail():
    assert False

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError("expected teardown failure")

def test_teardown(broken_teardown):
    pass
''', encoding='utf-8')
    report = tmp_path / 'result.json'
    result = run_entry(report, '-q', '-s', str(fixture))
    assert result.returncode == 1, result.stdout + result.stderr
    value = json.loads(report.read_text(encoding='utf-8'))
    assert value['counts'] == {'passed': 1, 'failed': 2, 'skipped': 1, 'xfailed': 1}
    assert value['collected'] == value['count'] == 5
    assert {node.rsplit('::', 1)[-1] for node in value['failed_nodeids']} == {'test_fail', 'test_teardown'}
    assert 'private-pytest-output' in value['output']
    assert 'private-pytest-output' not in result.stdout
    assert 'expected fixture failure' in value['output']
    failures = {row['phase']: row for row in value['failures']}
    assert set(failures) == {'call', 'teardown'}
    assert failures['call']['message'].startswith('AssertionError: expected fixture failure')
    assert len(failures['call']['message']) == 1600
    assert failures['teardown']['message'] == 'RuntimeError: expected teardown failure'
    assert all(row['file'].endswith(fixture.name) and row['line'] > 0 for row in failures.values())
    assert '失败原因 [call]' in result.stdout and 'expected fixture failure' in result.stdout
    assert value['slow'] and value['run_id']
    assert all(set(row['phases']) == {'setup', 'call', 'teardown'} for row in value['slow'])
    failed_nodes = value['failed_nodeids']

    repeated = run_entry(report, '--rerun-failed')
    assert repeated.returncode == 1, repeated.stdout + repeated.stderr
    feedback = json.loads(report.read_text(encoding='utf-8'))
    assert feedback['scope'] == 'previous_failed_nodes'
    assert feedback['selection'] == failed_nodes
    assert feedback['collected'] == feedback['count'] == 2
    assert feedback['counts'] == {'failed': 2}
    assert '不代表原范围或全量通过' in repeated.stdout


def test_full_output_preserves_pytest_filter_and_empty_failure_rerun_does_not_expand(tmp_path):
    fixture = tmp_path / 'test_runner_filter.py'
    fixture.write_text('''
def test_selected():
    print("visible-pytest-output")

def test_unselected():
    raise AssertionError("filter must exclude this test")
''', encoding='utf-8')
    report = tmp_path / 'result.json'
    result = run_entry(report, '--full-output', '-q', '-s', '-k', 'selected and not unselected', str(fixture))
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'visible-pytest-output' in result.stdout
    previous = report.read_bytes()
    feedback = json.loads(previous)
    assert feedback['count'] == 1 and feedback['counts'] == {'passed': 1}
    assert feedback['arguments'][-1] == str(fixture)
    repeated = run_entry(report, '--rerun-failed')
    assert repeated.returncode == 2
    assert '未启动测试，也未回落到全量' in repeated.stderr
    assert report.read_bytes() == previous


def test_report_file_requires_its_value_before_any_test_run(tmp_path):
    report = tmp_path / 'result.json'
    for following_option in ('--full-output', '-q'):
        result = run_entry(report, '--report-file', following_option)
        assert result.returncode == 2
        assert '--report-file 需要' in result.stderr
        assert '运行中' not in result.stdout
        assert not report.exists()


def test_collection_failure_has_a_bounded_reason_and_requires_an_explicit_rerun(tmp_path):
    fixture = tmp_path / 'test_collection_failure.py'
    fixture.write_text('raise RuntimeError("expected collection failure")\n', encoding='utf-8')
    report = tmp_path / 'result.json'
    result = run_entry(report, '-q', str(fixture))
    assert result.returncode == 2, result.stdout + result.stderr
    previous = report.read_bytes()
    value = json.loads(previous)
    assert value['failed_nodeids'] == [] and len(value['collection_errors']) == 1
    failure, = value['failures']
    assert failure['phase'] == 'collect'
    assert failure['file'].endswith(fixture.name) and failure['line'] == 1
    assert failure['message'] == 'RuntimeError: expected collection failure'
    assert 'expected collection failure' in result.stdout
    repeated = run_entry(report, '--rerun-failed')
    assert repeated.returncode == 2
    assert '收集阶段失败' in repeated.stderr and fixture.name in repeated.stderr
    assert 'expected collection failure' in repeated.stderr
    assert '显式选择' in repeated.stderr and '未启动测试，也未回落到全量' in repeated.stderr
    assert '运行中' not in repeated.stdout
    assert report.read_bytes() == previous
    help_result = run_entry(report, '--help')
    assert help_result.returncode == 0, help_result.stdout + help_result.stderr
    assert '--full-output' in help_result.stdout and '--maxfail' in help_result.stdout
    assert report.read_bytes() == previous
