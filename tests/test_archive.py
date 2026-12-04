import csv
import fcntl
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from barometer.actions import archive_old_data
from barometer.data import load_data, setup_logging
from barometer.paths import get_archive_dir, get_data_dir, get_logs_dir
from barometer_logger import BarometerScraper


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch.object(Path, 'home', return_value=Path(temp.name))
        home.start()
        self.addCleanup(home.stop)
        self.live = get_data_dir() / 'readings.csv'
        self.header = ['timestamp', 'pressure_pa', 'pressure_hpa']

    def row(self, age, pressure):
        return [(datetime.now() - timedelta(days=age)).isoformat(),
                str(pressure), str(pressure / 100)]

    def write(self, path, rows):
        with path.open('w', newline='') as stream:
            csv.writer(stream).writerows([self.header, *rows])

    def read(self, path):
        with path.open(newline='') as stream:
            return list(csv.reader(stream))

    def test_repeated_archives_preserve_legacy_files_and_all_readings(self):
        month = get_archive_dir() / datetime.now().strftime('%Y-%m')
        month.mkdir()
        legacy = month / 'readings_archive.csv'
        self.write(legacy, [self.row(150, 100100)])
        before = legacy.read_bytes()
        self.write(self.live, [self.row(100, 100200), self.row(80, 100300),
                               self.row(1, 100400)])
        for days in [90, 70]:
            self.assertEqual(archive_old_data(days)['archived_items'], 1)
        self.assertEqual(archive_old_data(70)['archived_items'], 0)
        self.assertEqual(len(list(month.glob('*.csv'))), 3)
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(load_data(True)['pressure_pa'].tolist(),
                         [100100, 100200, 100300, 100400])

    def test_archiving_preserves_raw_records_and_live_permissions(self):
        self.header.append('note')
        old = self.row(100, 100000) + ['a,b']
        bad = ['unknown', '0010', '0.1', 'repair me']
        self.write(self.live, [old, old, bad])
        self.live.chmod(0o640)
        result = archive_old_data()
        self.assertTrue(result['success'], result)
        archived, = result['archive_path'].glob('*.csv')
        self.assertEqual(self.read(archived), [self.header, old, old])
        self.assertEqual(self.read(self.live), [self.header, bad])
        self.assertEqual(self.live.stat().st_mode & 0o777, 0o640)

    def test_failed_live_replacement_can_be_retried(self):
        self.write(self.live, [self.row(100, 100100)])
        original = self.live.read_bytes()
        with patch('barometer.actions.os.replace', side_effect=OSError('disk error')):
            with self.assertLogs(level='ERROR'):
                self.assertFalse(archive_old_data()['success'])
        self.assertEqual(self.live.read_bytes(), original)
        self.assertTrue(archive_old_data()['success'])
        self.assertEqual(self.read(self.live), [self.header])
        self.assertEqual(len(list(get_archive_dir().rglob('*.csv'))), 1)
        self.assertFalse(list(self.live.parent.parent.rglob('*.tmp')))

    def test_unpublished_archive_leaves_live_data_intact(self):
        self.write(self.live, [self.row(100, 100100)])
        original = self.live.read_bytes()
        with patch('barometer.actions.os.rename', side_effect=OSError('disk error')):
            with self.assertLogs(level='ERROR'):
                self.assertFalse(archive_old_data()['success'])
        self.assertEqual(self.live.read_bytes(), original)
        self.assertFalse(list(get_archive_dir().rglob('*.csv')))

    def test_scrape_waiting_during_replacement_appends_to_new_file(self):
        self.write(self.live, [self.row(100, 100100)])
        replacing, contested = Event(), Event()
        replace, flock = os.replace, fcntl.flock

        def pause_before_replace(source, destination):
            replacing.set()
            if not contested.wait(5):
                raise TimeoutError('writer did not contend for the archive lock')
            replace(source, destination)

        def check_contention(fd, mode):
            if replacing.is_set():
                try:
                    flock(fd, mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    contested.set()
            flock(fd, mode)

        scraper = BarometerScraper.__new__(BarometerScraper)
        with patch('os.replace', side_effect=pause_before_replace), \
                patch('fcntl.flock', side_effect=check_contention), ThreadPoolExecutor() as pool:
            archive = pool.submit(archive_old_data)
            self.assertTrue(replacing.wait(5))
            self.assertTrue(scraper.save_reading(100200))
            self.assertTrue(archive.result()['success'])
        self.assertEqual(load_data()['pressure_pa'].tolist(), [100200])
        self.assertEqual(load_data(True)['pressure_pa'].tolist(), [100100, 100200])

    def test_open_logger_continues_across_repeated_rotations(self):
        log = get_logs_dir() / 'barometer.log'
        logger = logging.Logger('archive-test')
        with patch('logging.basicConfig') as configure:
            setup_logging()
        handler, console = configure.call_args.kwargs['handlers']
        self.addCleanup(handler.close)
        self.addCleanup(console.close)
        logger.addHandler(handler)
        month = get_archive_dir() / datetime.now().strftime('%Y-%m')
        month.mkdir()
        legacy = month / 'barometer.log'
        legacy.write_text('legacy')
        for message in ('first batch', 'second batch'):
            logger.info(message)
            with log.open('ab') as stream:
                stream.truncate(10 * 1024 * 1024 + 1)
            self.assertEqual(archive_old_data()['archived_items'], 1)
        logger.info('after rotation')
        self.assertEqual(log.read_text().strip(), 'after rotation')
        self.assertEqual(legacy.read_text(), 'legacy')
        starts = []
        for path in month.glob('barometer_*.log'):
            with path.open() as stream:
                starts.append(stream.readline().strip())
        self.assertCountEqual(starts, ['first batch', 'second batch'])


if __name__ == '__main__':
    unittest.main()
