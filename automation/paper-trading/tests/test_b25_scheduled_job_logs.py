"""B25: scheduled jobs write no stdout start/finish lines."""
import io, json, sys, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import render_app as ra


class B25JobLogTests(unittest.TestCase):
    def _supervisor(self):
        sup = object.__new__(ra.Supervisor)
        sup.store = object()
        sup.namespace = 'paper_v2'
        sup.owner_id = 'test'
        sup._job_state_cache = None
        sup._health_force_refresh = False
        sup._job_runner = lambda job: (lambda name: {
            'exit_code': 0})
        return sup

    def test_start_and_finish_lines_emitted(self):
        sup = self._supervisor()
        buf = io.StringIO()
        with patch.object(ra.rfs, 'record_job_start',
                          return_value=True), \
             patch.object(ra.rfs, 'record_job_finish'), \
             patch.object(ra.rj, 'run_job',
                          return_value={'exit_code': 0}), \
             patch.object(ra, '_record_job_telemetry'), \
             redirect_stdout(buf):
            sup._run_job_sync({'name': 'preflight'})
        lines = [json.loads(x) for x in buf.getvalue().splitlines()
                 if x.strip().startswith('{')]
        events = [x for x in lines
                  if x.get('event') == 'scheduled_job']
        self.assertEqual([x['phase'] for x in events],
                         ['start', 'finish'])
        self.assertEqual(events[0]['job'], 'preflight')
        self.assertIn('at_IST', events[0])
        self.assertEqual(events[1]['status'], 'ok')
        self.assertIn('duration_s', events[1])
        self.assertNotIn('secret', buf.getvalue().lower())

    def test_failure_finish_line(self):
        sup = self._supervisor()
        buf = io.StringIO()
        with patch.object(ra.rfs, 'record_job_start',
                          return_value=True), \
             patch.object(ra.rfs, 'record_job_finish'), \
             patch.object(ra.rj, 'run_job',
                          return_value={'exit_code': 1}), \
             patch.object(ra, '_record_job_telemetry'), \
             redirect_stdout(buf):
            sup._run_job_sync({'name': 'record_outages'})
        events = [json.loads(x) for x in buf.getvalue().splitlines()
                  if '"scheduled_job"' in x]
        self.assertEqual(events[-1]['status'], 'error')


if __name__ == '__main__':
    unittest.main()
