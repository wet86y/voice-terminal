"""普通日志复用控制诊断队列，慢输出不阻塞调用方。"""
import subprocess
import sys


def test_ordinary_logs_use_the_existing_background_writer_and_flush_in_order(tmp_path):
    script = r'''
import logging,sys,threading
from pathlib import Path
import voice_terminal.logging_setup as setup
root=Path(sys.argv[1])
setup.configure_logging(root/'voice-server.log')
setup.flush_audit_logs()
entered,release,finished=threading.Event(),threading.Event(),threading.Event()
threads=[]
main=threading.get_ident()
class SlowFormatter(logging.Formatter):
    def format(self,record):
        if 'blocked-output' in record.getMessage():
            entered.set()
            threads.append(threading.get_ident())
            release.wait(3)
            finished.set()
        return super().format(record)
handler=next(h for h in setup._speaker_audit_listener.handlers if isinstance(h,logging.FileHandler))
handler.setFormatter(SlowFormatter('%(message)s'))
state={'version':1}
try:
    logging.getLogger('voice_terminal.test').info('blocked-output %s',state)
    assert entered.wait(1)
    assert not finished.is_set(), '慢格式化和写出不能阻塞主调用方'
    state['version']=2
finally:
    release.set()
setup.flush_audit_logs()
assert threads and all(t!=main for t in threads)
try:
    raise ValueError('synthetic-error')
except ValueError:
    logging.getLogger('voice_terminal.test').exception('terminal-error')
assert setup.enqueue_context_audit(lambda write: logging.getLogger('voice_terminal.test').warning('deferred-warning'))
setup.flush_audit_logs()
text=(root/'voice-server.log').read_text(encoding='utf-8')
assert "blocked-output {'version': 1}" in text and "blocked-output {'version': 2}" not in text
assert 'terminal-error' in text and 'ValueError: synthetic-error' in text
assert 'deferred-warning' in text
setup._stop_context_audit()
setup.configure_logging(root/'second.log')
logging.getLogger('voice_terminal.test').info('after-reconfigure')
setup._stop_context_audit()
assert 'after-reconfigure' in (root/'second.log').read_text(encoding='utf-8')
logging.shutdown()
'''
    result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(tmp_path)],
        capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
