from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from click.testing import CliRunner

from barometer_logger import cli


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch.object(Path, 'home', return_value=Path(temp.name))
        home.start()
        self.addCleanup(home.stop)
        logging_setup = patch('barometer_logger.setup_logging')
        logging_setup.start()
        self.addCleanup(logging_setup.stop)
        self.runner = CliRunner()

    def test_missing_config_returns_failure(self):
        for command in ('test', 'scrape'):
            with self.subTest(command=command):
                result = self.runner.invoke(cli, [command])
                self.assertEqual(result.exit_code, 1)
                self.assertIn('config.yaml', result.output)

    def test_router_check_reports_connection_and_extraction_failures(self):
        with patch('barometer_logger.BarometerScraper') as factory:
            scraper = factory.return_value
            scraper.login.return_value = None
            result = self.runner.invoke(cli, ['test'])
            self.assertEqual(result.exit_code, 1)
            self.assertIn('Connection failed', result.output)
            scraper.extract_barometer_value.assert_not_called()

            scraper.login.return_value = SimpleNamespace(text='router response')
            scraper.extract_barometer_value.return_value = None
            result = self.runner.invoke(cli, ['test'])
            self.assertEqual(result.exit_code, 1)
            self.assertIn('Failed to extract pressure', result.output)

            scraper.extract_barometer_value.return_value = 100123
            result = self.runner.invoke(cli, ['test'])
            self.assertEqual(result.exit_code, 0)
            self.assertIn('100123 Pa', result.output)

    def test_successful_scrape_and_empty_archive_exit_zero(self):
        with patch('barometer_logger.scrape_single_reading',
                   return_value={'success': True, 'message': 'Reading saved'}):
            result = self.runner.invoke(cli, ['scrape'])
            self.assertEqual(result.exit_code, 0)
            self.assertIn('Reading saved', result.output)
        result = self.runner.invoke(cli, ['archive', '--yes'])
        self.assertEqual(result.exit_code, 0)
        self.assertIn('No items needed archiving', result.output)

    def test_action_failures_reach_the_cli(self):
        for args, action in [
            (['archive', '--yes'], 'barometer_logger.archive_old_data'),
            (['start'], 'barometer.background.start_monitoring'),
            (['stop'], 'barometer.background.stop_monitoring'),
        ]:
            with self.subTest(args=args), patch(action, return_value={
                    'success': False, 'message': 'Action failed'}):
                result = self.runner.invoke(cli, args)
                self.assertEqual(result.exit_code, 1)
                self.assertIn('Action failed', result.output)

    def test_interrupted_start_reports_stop_result(self):
        finished = Mock()
        with patch('barometer.background.start_monitoring', return_value={
                'success': True, 'message': 'Started', 'pid': 123,
                'run_id': 'first-run', 'finished': finished}), \
                patch('barometer.background.stop_monitoring') as stop:
            for success in (True, False):
                with self.subTest(success=success):
                    finished.wait.side_effect = [KeyboardInterrupt, True]
                    message = 'Stop signal sent' if success else 'Stop failed'
                    stop.return_value = {'success': success, 'message': message}
                    result = self.runner.invoke(cli, ['start'])
                    self.assertEqual(result.exit_code, 0 if success else 1)
                    self.assertIn(message, result.output)
                    stop.assert_called_with(run_id='first-run')

    def test_web_port_is_validated_and_used(self):
        with patch('web.app.create_app') as factory:
            for value in ('0', '65536', 'abc'):
                with self.subTest(value=value):
                    result = self.runner.invoke(cli, ['web', '--port', value])
                    self.assertEqual(result.exit_code, 2)
                    factory.assert_not_called()
            for args, port in [([], 5888), (['--port', '6123'], 6123),
                               (['--port', '1'], 1), (['--port', '65535'], 65535)]:
                with self.subTest(port=port):
                    result = self.runner.invoke(cli, ['web', *args])
                    self.assertEqual(result.exit_code, 0)
                    self.assertIn(f'http://127.0.0.1:{port}', result.output)
                    factory.return_value.run.assert_called_with(host='127.0.0.1', port=port)
