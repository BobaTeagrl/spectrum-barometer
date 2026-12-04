from barometer.paths import get_data_dir, get_archive_dir
import pandas
from contextlib import contextmanager
import fcntl
from logging.handlers import WatchedFileHandler
import logging
from barometer.paths import get_logs_dir


def _read_and_clean(csv_path):
    #drop rows with bad timestamps instead of letting them become NaT
    #and messing up sort order / "latest reading"
    df = pandas.read_csv(csv_path)
    df['timestamp'] = pandas.to_datetime(df['timestamp'], format='ISO8601', errors='coerce')

    bad_rows = df['timestamp'].isna().sum()
    if bad_rows:
        logging.warning(
            f"Dropped {bad_rows} row(s) with unparseable/missing timestamp from {csv_path}"
        )
        df = df.dropna(subset=['timestamp'])

    return df


@contextmanager
def readings_lock(*, shared=False):
    # The CSV itself is replaced during archiving, so lock a stable sibling.
    with (get_data_dir() / '.readings.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def load_data(include_archives=False):
    with readings_lock(shared=True):
        return _load_data(include_archives)


def _load_data(include_archives):
    data_file = get_data_dir() / 'readings.csv'

    if not data_file.exists():
        return None

    dfs = []
    df = _read_and_clean(data_file)
    dfs.append(df)

    if include_archives:
        archive_dir = get_archive_dir()
        if archive_dir.exists():
            for csv_file in archive_dir.rglob('*.csv'):
                dfs.append(_read_and_clean(csv_file))

    if not dfs:
        return None

    combined = pandas.concat(dfs, ignore_index=True)
    combined = combined.sort_values('timestamp').reset_index(drop=True)
    combined = combined.drop_duplicates(subset=['timestamp'], keep='last')

    return combined


def setup_logging(verbose=False):
    # configure logging
    level = logging.DEBUG if verbose else logging.INFO
    log_file = get_logs_dir() / 'barometer.log'

    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            WatchedFileHandler(log_file),
            logging.StreamHandler()
        ]
    )