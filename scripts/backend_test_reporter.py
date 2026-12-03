"""后端测试的轻量反馈；不共享 pytest 缓存、事件循环或业务夹具。"""
from collections import Counter


class BackendTestReporter:
    def __init__(self):
        self.collected = 0
        self.selection = []
        self.collect_only = False
        self.outcomes = {}
        self.durations = Counter()
        self.phase_durations = {}
        self.collection_errors = []
        self.failures = []

    def record_failure(self, report, phase):
        crash = getattr(report.longrepr, 'reprcrash', None)
        location = getattr(report, 'location', None)
        if crash is not None:
            path, line, message = str(crash.path), crash.lineno, crash.message
        elif location is not None:
            path = location[0]
            line = location[1] + 1 if location[1] is not None else None
            message = str(report.longrepr)
        else:
            path, line, message = report.nodeid, None, str(report.longrepr)
        self.failures.append({'nodeid': report.nodeid, 'phase': phase,
                              'file': path, 'line': line, 'message': message[:1600]})

    def pytest_collection_finish(self, session):
        self.collected = len(session.items)
        self.selection = list(session.config.args)
        self.collect_only = session.config.option.collectonly

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_errors.append(report.nodeid)
            self.record_failure(report, 'collect')

    def pytest_runtest_logreport(self, report):
        self.durations[report.nodeid] += report.duration
        phases = self.phase_durations.setdefault(report.nodeid, Counter())
        phases[report.when] += report.duration
        previous = self.outcomes.get(report.nodeid)
        if report.failed:
            self.outcomes[report.nodeid] = 'failed'
            self.record_failure(report, report.when)
        elif previous != 'failed' and report.skipped:
            self.outcomes[report.nodeid] = 'xfailed' if hasattr(report, 'wasxfail') else 'skipped'
        elif previous is None and report.when == 'call' and report.passed:
            self.outcomes[report.nodeid] = 'xpassed' if hasattr(report, 'wasxfail') else 'passed'

    def result(self):
        return {
            'collected': self.collected,
            'selection': self.selection,
            'collect_only': self.collect_only,
            'count': len(self.outcomes),
            'counts': dict(Counter(self.outcomes.values())),
            'failed_nodeids': [node for node, outcome in self.outcomes.items() if outcome == 'failed'],
            'collection_errors': self.collection_errors,
            'failures': self.failures,
            'slow': [{'nodeid': node, 'seconds': round(seconds, 4),
                      'phases': {phase: round(self.phase_durations[node][phase], 4)
                                 for phase in ('setup', 'call', 'teardown')}}
                     for node, seconds in self.durations.most_common(5)],
        }
