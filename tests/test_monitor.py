from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from flask import Flask

from barometer import background
from barometer_logger import cli
from web.routes import bp


class MonitorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        home = patch.object(Path, 'home', return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def test_intervals_validated_before_start(self):
        app = Flask('web')
        app.config.update(TESTING=True, SECRET_KEY='test')
        app.register_blueprint(bp)
        with patch('barometer_logger.setup_logging'):
            for interval in ('0', '-1', 'invalid'):
                result = CliRunner().invoke(cli, ['start', '-i', interval])
                self.assertEqual(result.exit_code, 2)
                response = app.test_client().post('/monitor/start', data={'interval': interval},
                                                  follow_redirects=True)
                self.assertIn(b'Interval must be a positive integer', response.data)
        self.assertFalse(background.start_monitoring(0)['success'])
        self.assertFalse(background.get_state_file().exists())
        self.assertFalse(background.get_pid_file().exists())

    def test_racing_start_status_and_replacement(self):
        starting, publish, scraping, finish_scrape = Event(), Event(), Event(), Event()
        write_pid = background._write_pid_record

        def delayed_pid():
            starting.set()
            if not publish.wait(5):
                raise TimeoutError('test did not release startup')
            return write_pid()

        def scrape():
            scraping.set()
            finish_scrape.wait(5)
            return {'success': True, 'pressure': 1000}

        with patch.object(background, '_write_pid_record', side_effect=delayed_pid), \
                patch('barometer.actions.scrape_single_reading', side_effect=scrape), \
                ThreadPoolExecutor() as pool:
            first = pool.submit(background.start_monitoring)
            self.assertTrue(starting.wait(3))
            status = pool.submit(background.get_monitor_info)
            second = pool.submit(background.start_monitoring)
            publish.set()
            run = first.result(timeout=3)
            self.assertTrue(run['success'])
            self.assertTrue(status.result(timeout=3)['running'])
            self.assertFalse(second.result(timeout=3)['success'])
            self.assertTrue(scraping.wait(3))
            self.assertTrue(background.stop_monitoring(wait_seconds=0)['success'])
            self.assertTrue(background.get_monitor_info()['stopping'])
            self.assertFalse(background.start_monitoring()['success'])
            finish_scrape.set()
            self.assertTrue(run['finished'].wait(3))
            replacement = background.start_monitoring()
            try:
                self.assertTrue(replacement['success'])
                background.stop_monitoring(run_id=run['run_id'])
                self.assertTrue(background.is_monitoring())
            finally:
                background.stop_monitoring()
                self.assertTrue(replacement['finished'].wait(3))

    def test_cli_foreground_exits_when_another_process_stops_run(self):
        script = """
import sys
from pathlib import Path
from unittest.mock import patch
from barometer_logger import cli
def scrape():
    print('worker ready', flush=True)
    return {'success': True, 'pressure': 1000}
with patch.object(Path, 'home', return_value=Path(sys.argv[1])), \\
        patch('barometer.actions.scrape_single_reading', side_effect=scrape):
    cli(['start'], prog_name='barometer')
"""
        proc = subprocess.Popen([sys.executable, '-u', '-c', script, str(self.home)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # Wait on the state instead of relying on subprocess output buffering.
            deadline = time.monotonic() + 10
            while not background.is_monitoring() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(background.is_monitoring())
            self.assertTrue(background.stop_monitoring()['success'])
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertIn('Monitoring started', stdout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
