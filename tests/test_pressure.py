import csv
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from barometer.paths import get_config_file, get_data_dir
from barometer_logger import BarometerScraper, cli


def router_table(setting, other_setting='2'):
    return f"""<table>
        <tr><th>Field</th><th>Setting</th></tr>
        <tr><td>Other field</td><td>{escape(other_setting)}</td></tr>
        <tr><td>Barometer Value</td><td>{escape(setting)}</td></tr>
    </table>"""


class PressureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch.object(Path, 'home', return_value=Path(temp.name))
        home.start()
        self.addCleanup(home.stop)
        get_config_file().write_text('url: https://router.invalid/\nusername: test\npassword: test\n')
        self.scraper = BarometerScraper()
        self.addCleanup(self.scraper.session.close)

    def test_numeric_and_mixed_setting_columns(self):
        for cell, other in [('100123', '2'), ('100123.0', '2.5'),
                            ('100123', 'enabled'), ('100123.00', 'enabled'),
                            (' 100123 Pa ', 'enabled'), ('100,123 Pa', 'enabled')]:
            with self.subTest(cell=cell, other=other):
                pressure = self.scraper.extract_barometer_value(router_table(cell, other))
                self.assertIs(type(pressure), int)
                self.assertEqual(pressure, 100123)

    def test_documented_router_format(self):
        # Original scraper, commit 35f45b6, documents this exact Setting value.
        table = router_table('Pressure = 96231', 'enabled')
        self.assertEqual(self.scraper.extract_barometer_value(table), 96231)

    def test_invalid_cell_is_rejected_without_extracting_embedded_digits(self):
        for cell in ('', 'NaN', 'inf', '-inf', '0', '-100123', '100123.5',
                     '100123.5 Pa', 'error 404', '100123 Pa error 2', '1001 hPa',
                     'Pressure = -100123', '100,12,3', 'True'):
            with self.subTest(cell=cell), self.assertLogs(level='ERROR') as logs:
                self.assertIsNone(self.scraper.extract_barometer_value(router_table(cell)))
                self.assertTrue(any('Could not parse pressure' in msg for msg in logs.output))

    def test_cli_scrape_saves_numeric_reading_and_leaves_csv_intact_on_error(self):
        runner = CliRunner()
        readings = get_data_dir() / 'readings.csv'
        response = SimpleNamespace(status_code=200, text=router_table('error 404'))
        with patch('requests.Session.get', return_value=response), patch('barometer_logger.setup_logging'):
            with self.assertLogs(level='ERROR'):
                self.assertEqual(runner.invoke(cli, ['scrape']).exit_code, 1)
            self.assertFalse(readings.exists())

            response.text = router_table('100123')
            check = runner.invoke(cli, ['test'])
            self.assertEqual(check.exit_code, 0, check.output)
            self.assertIn('100123 Pa (1001.23 hPa)', check.output)
            result = runner.invoke(cli, ['scrape'])
            self.assertEqual(result.exit_code, 0, result.output)
            with readings.open(newline='') as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row['pressure_pa'], '100123')
            self.assertEqual(row['pressure_hpa'], '1001.23')

            saved = readings.read_bytes()
            response.text = router_table('100123.5')
            with self.assertLogs(level='ERROR'):
                failed = runner.invoke(cli, ['scrape'])
            self.assertEqual(failed.exit_code, 1)
            self.assertEqual(readings.read_bytes(), saved)
