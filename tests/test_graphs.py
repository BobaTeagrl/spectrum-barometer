from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas
from matplotlib import pyplot as plt
from unittest.mock import patch

from click.testing import CliRunner
from flask import Flask
from lxml import html

from barometer.graphs import GRAPH_RENDERERS, generate_dashboard, generate_graph
from barometer.paths import get_archive_dir, get_data_dir, get_graphs_dir
from barometer_logger import cli
from web.routes import bp


class GraphTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = patch.object(Path, 'home', return_value=Path(directory.name))
        home.start()
        self.addCleanup(home.stop)
        setup_logging = patch('barometer_logger.setup_logging')
        setup_logging.start()
        self.addCleanup(setup_logging.stop)
        app = Flask('web')
        app.config.update(TESTING=True, SECRET_KEY='test')
        app.register_blueprint(bp)
        self.client = app.test_client()
        self.runner = CliRunner()

    def readings(self, age=0):
        now = datetime.now() - timedelta(days=age)
        rows = ['timestamp,pressure_pa,pressure_hpa']
        for i in range(3):
            rows.append(f'{(now - timedelta(hours=i)).isoformat()},{100000+i},{1000+i/100}')
        (get_data_dir() / 'readings.csv').write_text('\n'.join(rows) + '\n')

    def generate_web(self, kind):
        return self.client.post('/generate', data={'graph_type': kind}, follow_redirects=True)

    def check_initial_image(self, response, filename):
        src, = html.fromstring(response.data).xpath('//img[@id="currentGraph"]/@src')
        self.assertEqual(src.split('?')[0], '/graph/' + filename)
        image = self.client.get(src)
        try:
            self.assertEqual(image.status_code, 200)
            self.assertEqual(image.mimetype, 'image/png')
        finally:
            image.close()

    def test_all_from_fresh_dashboard(self):
        self.readings()
        response = self.generate_web('all')
        self.assertIn(b'Generated 7 graphs successfully', response.data)
        self.check_initial_image(response, 'pressure.png')
        expected = {'pressure.png', 'pressure_line.png', 'pressure_smooth.png',
                    'pressure_area.png', 'pressure_daily.png', 'pressure_distribution.png',
                    'pressure_change.png'}
        links = html.fromstring(response.data).xpath('//button[@data-src]/@data-src')
        self.assertCountEqual([link.split('?')[0] for link in links],
                              ['/graph/' + name for name in expected])
        for name in expected:
            with (get_graphs_dir() / name).open('rb') as image:
                self.assertEqual(image.read(8), b'\x89PNG\r\n\x1a\n')

    def test_include_archives_checkbox_respects_date_range(self):
        self.readings(age=10)
        (get_data_dir() / 'readings.csv').rename(get_archive_dir() / 'readings_archive.csv')
        page = html.fromstring(self.client.get('/').data)
        form, = page.xpath('//form[@action="/generate"]')
        checkbox, = form.xpath('.//input[@type="checkbox" and @name="include_archives"]')
        self.assertIsNone(checkbox.get('checked'))

        fields = {'graph_type': 'line', 'days': '30'}
        def submit():
            return self.client.post(form.action, data=fields, follow_redirects=True)

        self.assertIn(b'No data available to graph', submit().data)
        fields[checkbox.name] = checkbox.get('value')
        self.check_initial_image(submit(), 'pressure_line.png')
        fields['graph_type'] = 'all'
        self.assertIn(b'Generated 7 graphs successfully', submit().data)
        fields['days'] = '7'
        self.assertIn(b'No data available for the last 7 days', submit().data)

    def test_cli_batch_preserves_custom_names(self):
        self.readings()
        output = get_graphs_dir() / 'weather.svg'
        result = self.runner.invoke(cli, ['graph', '--type', 'all', '-o', str(output)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Generated 7 graphs', result.output)
        self.assertEqual(set(output.parent.glob('*')),
                         {output.with_name(f'weather_{kind}.svg') for kind in GRAPH_RENDERERS})

    def test_empty_and_out_of_range_readings_report_failure(self):
        for age, expected in [(None, 'No data available to graph'),
                              (30, 'No data available for the last 7 days')]:
            with self.subTest(age=age):
                if age is not None:
                    self.readings(age)
                result = self.runner.invoke(cli, ['graph', '--type', 'all'])
                self.assertEqual(result.exit_code, 1)
                self.assertIn(expected, result.output)
                for kind in ('all', 'dashboard'):
                    page = html.fromstring(self.generate_web(kind).data)
                    self.assertIn(expected, page.xpath('string(//div[@class="flash error"])'))
                    self.assertFalse(page.xpath('//img[@id="currentGraph"]'))

    def test_failure_names_graph_and_preserves_previous_image(self):
        self.readings()
        smooth = get_graphs_dir() / 'pressure_smooth.png'
        smooth.write_bytes(b'old image')

        def fail_mid_write(df, path, days):
            Path(path).write_bytes(b'partial image')
            raise OSError('write failed')

        with patch.dict(GRAPH_RENDERERS, smooth=fail_mid_write):
            result = self.runner.invoke(cli, ['graph', '-t', 'all'])
            self.assertEqual(result.exit_code, 1)
            self.assertIn('smooth graph (1 of 7 graphs saved): write failed', result.output)
            page = html.fromstring(self.generate_web('all').data)
            self.assertIn('1 of 7 graphs saved', page.xpath('string(//div[@class="flash error"])'))
        self.assertEqual(smooth.read_bytes(), b'old image')
        self.assertCountEqual([p.name for p in get_graphs_dir().iterdir()],
                              ['pressure_line.png', 'pressure_smooth.png'])

    def test_viewer_handles_one_graph_and_legacy_dashboard(self):
        self.readings()
        response = self.generate_web('line')
        self.check_initial_image(response, 'pressure_line.png')
        self.assertEqual(len(html.fromstring(response.data).xpath('//button[@data-src]')), 1)
        legacy = get_graphs_dir() / 'pressure_dashboard.png'
        (get_graphs_dir() / 'pressure_line.png').rename(legacy)
        self.check_initial_image(self.client.get('/'), legacy.name)
        path = generate_graph(graph_type='dashboard')
        self.assertEqual(path, get_graphs_dir() / 'pressure.png')
        self.check_initial_image(self.client.get('/'), path.name)

    def test_cli_line_graph_preserves_dashboard(self):
        self.readings()
        dashboard = generate_graph(graph_type='dashboard')
        before = dashboard.read_bytes()
        result = self.runner.invoke(cli, ['graph', '--type', 'line'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(dashboard.read_bytes(), before)
        self.assertTrue((get_graphs_dir() / 'pressure_line.png').exists())

    def test_trend_uses_distinct_readings_in_last_24_hours(self):
        now = datetime.now()
        for ages, pressures, label in [
                ([26, 3, 2, 1], [1100, 990, 995, 1000], '+10.00 hPa'),
                ([2, 1], [1000, 990], 'FALLING'),
                ([2, 1], [1000, 1000], 'STABLE'),
                ([30, 1], [990, 1000], 'Insufficient history')]:
            df = pandas.DataFrame({'timestamp': [now - timedelta(hours=h) for h in ages],
                                   'pressure_hpa': pressures})
            labels = []

            def inspect_figure(*args, **kwargs):
                labels.extend(text.get_text() for text in plt.gcf().axes[-1].texts)

            with self.subTest(label=label), patch.object(plt, 'savefig', side_effect=inspect_figure):
                generate_dashboard(df, 'unused.png', 7)
                self.assertIn(label, ' '.join(labels))
