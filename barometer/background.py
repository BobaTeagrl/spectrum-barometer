"""Background monitoring using threading with file-based state"""
import threading
import time
import os
import logging
import psutil
from barometer.paths import get_app_dir
from datetime import datetime
from pathlib import Path


def get_state_file():
    """Get path to state file"""
    return get_app_dir() / 'monitor.state'


def get_interval_file():
    """Get path to interval file"""
    return get_app_dir() / 'monitor.interval'


def get_pid_file():
    """Get path to PID file"""
    return get_app_dir() / 'monitor.pid'


def get_owner_file():
    """Get path to owner file (kept around, not used for access control anymore)"""
    return get_app_dir() / 'monitor.owner'


def _all_state_files():
    return [get_state_file(), get_pid_file(), get_interval_file(), get_owner_file()]


def _cleanup_state_files():
    for f in _all_state_files():
        f.unlink(missing_ok=True)


def _write_pid_record():
    # store pid and create_time together so a reused pid can't be mistaken 
    pid = os.getpid()
    try:
        create_time = psutil.Process(pid).create_time()
    except psutil.Error:
        create_time = None
    get_pid_file().write_text(f"{pid}:{create_time}")
    return pid


def _read_pid_record():
    pid_file = get_pid_file()
    if not pid_file.exists():
        return None, None
    try:
        text = pid_file.read_text().strip()
        pid_str, _, ct_str = text.partition(':')
        pid = int(pid_str)
        create_time = float(ct_str) if ct_str and ct_str != 'None' else None
        return pid, create_time
    except (ValueError, OSError):
        return None, None


def _process_still_matches(pid, create_time):
    # pid alone isn't enough it could've been recycled by a totally different process
    if pid is None:
        return False
    try:
        proc = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False

    if create_time is None:
        return True

    try:
        return abs(proc.create_time() - create_time) < 1.0
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def is_monitoring():
    """Check if monitoring thread is running"""
    state_file = get_state_file()

    if not state_file.exists():
        return False

    try:
        state = state_file.read_text().strip()
    except OSError:
        return False

    if state != 'running':
        return False

    pid, create_time = _read_pid_record()

    if _process_still_matches(pid, create_time):
        return True

    # stale files left over from a crash - clean up
    _cleanup_state_files()
    return False


def is_owned_by_current_process():
    """Kept for backwards compat, not used to gate start/stop anymore"""
    pid, _ = _read_pid_record()
    return pid == os.getpid()


def get_monitor_info():
    """Get monitoring status"""
    interval_file = get_interval_file()
    interval = 300

    if interval_file.exists():
        try:
            interval = int(interval_file.read_text().strip())
        except ValueError:
            pass

    running = is_monitoring()
    pid, _ = _read_pid_record() if running else (None, None)

    return {
        'running': running,
        'pid': pid,
        'interval': interval if running else None,
    }


# Thread management (only exists in the process that started it)
_monitor_thread = None


def _monitor_loop(interval):
    """Internal monitoring loop"""
    from barometer.actions import scrape_single_reading

    state_file = get_state_file()

    while state_file.exists() and state_file.read_text().strip() == 'running':
        try:
            result = scrape_single_reading()
            if result['success']:
                logging.info(f"Background scrape: {result['pressure']:.2f} hPa")
            else:
                logging.error(f"Background scrape failed: {result['message']}")
        except Exception as e:
            logging.error(f"Monitor error: {e}")

        # Sleep in small chunks so we can stop quickly
        for _ in range(interval):
            if not state_file.exists() or state_file.read_text().strip() != 'running':
                break
            time.sleep(1)

    _cleanup_state_files()
    logging.info("Background monitoring stopped")


def start_monitoring(interval=300):
    """Start monitoring in background thread"""
    global _monitor_thread

    state_file = get_state_file()
    interval_file = get_interval_file()

    # Check if already running (cleans up stale files automatically)
    if is_monitoring():
        pid, _ = _read_pid_record()
        return {
            'success': False,
            'message': 'Monitoring is already running',
            'pid': pid
        }

    try:
        state_file.write_text('running')
        interval_file.write_text(str(interval))
        current_pid = _write_pid_record()

        # Start thread
        _monitor_thread = threading.Thread(
            target=_monitor_loop,
            args=(interval,),
            daemon=True,
            name="BarometerMonitor"
        )
        _monitor_thread.start()

        return {
            'success': True,
            'message': f'Monitoring started (interval: {interval}s)',
            'pid': current_pid
        }
    except Exception as e:
        _cleanup_state_files()
        return {
            'success': False,
            'message': f'Failed to start: {e}',
            'pid': None
        }


def stop_monitoring(wait_seconds=3):
    """Stop background monitoring. Works from any process - signals the
    real owner through the state file instead of requiring a pid match."""
    state_file = get_state_file()

    if not state_file.exists():
        _cleanup_state_files()
        return {
            'success': False,
            'message': 'Monitoring is not running'
        }

    pid, create_time = _read_pid_record()

    if not _process_still_matches(pid, create_time):
        # owner's already dead/recycled, nothing to signal
        _cleanup_state_files()
        return {
            'success': True,
            'message': 'Cleared stale monitoring state (the process behind it was no longer running)'
        }

    state_file.write_text('stop')

    pid_file = get_pid_file()
    for _ in range(wait_seconds * 2):
        if not pid_file.exists():
            return {
                'success': True,
                'message': 'Monitoring stopped'
            }
        time.sleep(0.5)

    return {
        'success': True,
        'message': 'Stop signal sent - monitoring will halt within a few seconds'
    }