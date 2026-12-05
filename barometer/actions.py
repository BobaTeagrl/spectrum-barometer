import csv
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import logging
import os
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from uuid import uuid4

from barometer.paths import get_data_dir, get_archive_dir, get_logs_dir
from barometer.data import load_data, readings_lock


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _staged_csv(directory):
    # A .tmp suffix keeps an unfinished batch out of archive discovery.
    with NamedTemporaryFile(mode='w', dir=directory, suffix='.tmp',
                            encoding='utf-8', newline='', delete=False) as stream:
        try:
            yield stream
        finally:
            Path(stream.name).unlink(missing_ok=True)


def _archive_readings(archive_dir, cutoff):
    live = get_data_dir() / 'readings.csv'
    if not live.exists():
        return False

    with live.open(encoding='utf-8', newline='') as source:
        rows = csv.reader(source, strict=True)
        header = next(rows, None)
        if header is None:
            return False
        timestamp_index = header.index('timestamp')
        with _staged_csv(archive_dir) as batch, _staged_csv(live.parent) as recent:
            archive_writer = csv.writer(batch)
            recent_writer = csv.writer(recent)
            archive_writer.writerow(header)
            recent_writer.writerow(header)
            has_old_rows = False
            for row in rows:
                # Preserve unclassifiable records in the live file for recovery.
                try:
                    old = datetime.fromisoformat(row[timestamp_index]) < cutoff
                except (ValueError, IndexError, TypeError):
                    old = False
                if old:
                    archive_writer.writerow(row)
                    has_old_rows = True
                else:
                    recent_writer.writerow(row)

            if not has_old_rows:
                return False

            os.fchmod(recent.fileno(), S_IMODE(os.fstat(source.fileno()).st_mode))
            for stream in (batch, recent):
                stream.flush()
                os.fsync(stream.fileno())

            # Identical batches reuse their archive on a retry after interruption.
            digest = sha256()
            with open(batch.name, 'rb') as contents:
                for chunk in iter(lambda: contents.read(1024 * 1024), b''):
                    digest.update(chunk)
            archive = archive_dir / f'readings_archive_{digest.hexdigest()}.csv'
            if not archive.exists():
                os.rename(batch.name, archive)
            _sync_directory(archive_dir)
            os.replace(recent.name, live)
            _sync_directory(live.parent)
            return True


def archive_old_data(keep_days=90):
    """Move old readings and logs into this month's archive."""
    archived_items = 0
    archive_dir = None
    try:
        if keep_days < 0:
            raise ValueError('Retention must be zero or more days')
        now = datetime.now()
        cutoff = now - timedelta(days=keep_days)
        archive_dir = get_archive_dir() / now.strftime('%Y-%m')
        with readings_lock():
            archive_dir.mkdir(exist_ok=True)
            # Persist the directory chain before removing anything from live data.
            _sync_directory(archive_dir.parent.parent)
            _sync_directory(archive_dir.parent)
            if _archive_readings(archive_dir, cutoff):
                archived_items += 1

            log_file = get_logs_dir() / 'barometer.log'
            if log_file.exists() and log_file.stat().st_size > 10 * 1024 * 1024:
                # Open writers can finish on the old inode. WatchedFileHandler
                # reopens the live pathname on the next log message.
                log_file.rename(archive_dir / f'barometer_{uuid4().hex}.log')
                archived_items += 1
                _sync_directory(archive_dir)
                _sync_directory(log_file.parent)

        return {
            'success': True,
            'archived_items': archived_items,
            'message': (f'Archived {archived_items} item(s)' if archived_items
                        else 'No items needed archiving'),
            'archive_path': archive_dir if archived_items else None,
        }
    except Exception as e:
        logging.error(f"Archive failed: {e}")
        return {
            'success': False,
            'archived_items': archived_items,
            'message': f'Could not complete archive: {e}',
            'archive_path': archive_dir if archived_items else None,
        }


def get_statistics(include_archives=False):
    """
    Get statistical summary of collected data.
    
    Args:
        include_archives: Include archived data in stats
        
    Returns:
        dict or None: Statistics dictionary or None if no data
    """
    df = load_data(include_archives=include_archives)
    
    if df is None or df.empty:
        return None
    
    stats = {
        'total_readings': len(df),
        'first_reading': df['timestamp'].min(),
        'last_reading': df['timestamp'].max(),
        'duration_days': (df['timestamp'].max() - df['timestamp'].min()).days,
        'pressure': {
            'current': float(df['pressure_hpa'].iloc[-1]),
            'average': float(df['pressure_hpa'].mean()),
            'minimum': float(df['pressure_hpa'].min()),
            'maximum': float(df['pressure_hpa'].max()),
            'range': float(df['pressure_hpa'].max() - df['pressure_hpa'].min()),
            'std_dev': float(df['pressure_hpa'].std()),
        }
    }
    
    # Last 24 hours
    last_24h = df[df['timestamp'] > (datetime.now() - timedelta(hours=24))]
    if not last_24h.empty:
        stats['last_24h'] = {
            'readings': len(last_24h),
            'average': float(last_24h['pressure_hpa'].mean()),
            'change': float(last_24h['pressure_hpa'].iloc[-1] - last_24h['pressure_hpa'].iloc[0]),
        }
    
    return stats


def get_latest_reading():
    """
    Get the most recent pressure reading.
    
    Returns:
        dict or None: {'pressure': float, 'timestamp': datetime} or None
    """
    df = load_data()
    
    if df is None or df.empty:
        return None
    
    row = df.iloc[-1]
    return {
        'pressure': float(row['pressure_hpa']),  
        'timestamp': row['timestamp'],
    }

def scrape_single_reading():
    """
    Perform a single scrape and save reading.
    
    Returns:
        dict: {
            'success': bool,
            'pressure': float or None,
            'message': str
        }
    """
    from barometer_logger import BarometerScraper
    
    try:
        scraper = BarometerScraper()
        response = scraper.login()
        
        if not response:
            return {
                'success': False,
                'pressure': None,
                'message': 'Connection failed'
            }
        
        pressure = scraper.extract_barometer_value(response.text)
        
        if not pressure:
            return {
                'success': False,
                'pressure': None,
                'message': 'Failed to extract pressure value'
            }
        
        scraper.save_reading(pressure)
        
        return {
            'success': True,
            'pressure': pressure / 100,  # Convert to hPa
            'message': f'Reading saved: {pressure / 100:.2f} hPa'
        }
        
    except Exception as e:
        logging.error(f"Scrape failed: {e}")
        return {
            'success': False,
            'pressure': None,
            'message': f'Could not collect reading: {e}'
        }
