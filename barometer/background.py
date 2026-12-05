"""Background monitoring using threading with file-based state"""
import threading
import time
import os
import logging
import psutil
from barometer.paths import get_app_dir
from contextlib import contextmanager
import fcntl
from uuid import uuid4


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
    """Get the identity of this particular monitoring run"""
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


@contextmanager
def _monitor_lock():
    with (get_app_dir() / '.monitor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_text(path):
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ''


def _active_state():
    """Read under _monitor_lock. A stopping worker still owns its slot."""
    state = _read_text(get_state_file())
    if state in ('running', 'stop') and _process_still_matches(*_read_pid_record()):
        return state
    if state or get_pid_file().exists():
        _cleanup_state_files()
    return None


def get_monitor_info():
    with _monitor_lock():
        state = _active_state()
        pid, _ = _read_pid_record() if state else (None, None)
        try:
            interval = int(_read_text(get_interval_file())) if state else None
        except ValueError:
            interval = 300
        return {'running': state == 'running', 'stopping': state == 'stop',
                'pid': pid, 'interval': interval}


def is_monitoring():
    return get_monitor_info()['running']


def is_owned_by_current_process():
    with _monitor_lock():
        return bool(_active_state()) and _read_pid_record()[0] == os.getpid()


# Only the process that started this run needs a shutdown callback.
_local_owner = None


def stop_owned_monitor():
    owner = _local_owner
    if owner is not None and owner[0] == os.getpid():
        stop_monitoring(run_id=owner[1])


def _monitor_loop(interval, run_id, finished):
    global _local_owner
    from barometer.actions import scrape_single_reading

    try:
        next_reading = time.monotonic()
        while True:
            with _monitor_lock():
                if (_read_text(get_owner_file()) != run_id or
                        _read_text(get_state_file()) != 'running'):
                    break
            remaining = next_reading - time.monotonic()
            if remaining > 0:
                time.sleep(min(remaining, 1))
                continue
            try:
                result = scrape_single_reading()
                if result['success']:
                    logging.info(f"Background scrape: {result['pressure']:.2f} hPa")
                else:
                    logging.error(f"Background scrape failed: {result['message']}")
            except Exception:
                logging.exception("Monitor error")
            next_reading = time.monotonic() + interval
    finally:
        try:
            with _monitor_lock():
                if _read_text(get_owner_file()) == run_id:
                    _cleanup_state_files()
                if _local_owner == (os.getpid(), run_id):
                    _local_owner = None
        finally:
            finished.set()


def start_monitoring(interval=300):
    global _local_owner
    if type(interval) is not int or interval < 1:
        return {'success': False, 'message': 'Interval must be a positive integer in seconds', 'pid': None}

    with _monitor_lock():
        state = _active_state()
        if state:
            message = 'Monitoring is already running' if state == 'running' else 'Monitoring is stopping'
            return {'success': False, 'message': message, 'pid': _read_pid_record()[0]}

        run_id = uuid4().hex
        finished = threading.Event()
        try:
            pid = _write_pid_record()
            get_interval_file().write_text(str(interval))
            get_owner_file().write_text(run_id)
            # Publish last so older installations can also read the PID.
            get_state_file().write_text('running')
            worker = threading.Thread(target=_monitor_loop, args=(interval, run_id, finished),
                                      daemon=True, name="BarometerMonitor")
            worker.start()
            _local_owner = (pid, run_id)
        except Exception as exc:
            _cleanup_state_files()
            return {'success': False, 'message': f'Failed to start: {exc}', 'pid': None}
    return {'success': True, 'message': f'Monitoring started (interval: {interval}s)',
            'pid': pid, 'run_id': run_id, 'finished': finished}


def stop_monitoring(wait_seconds=3, *, run_id=None):
    """Public stop targets the active worker. Owner cleanup can target a specific run."""
    with _monitor_lock():
        had_state = get_state_file().exists()
        state = _active_state()
        owner = _read_text(get_owner_file())
        pid_record = _read_pid_record()
        if run_id is not None and (not state or owner != run_id):
            return {'success': True, 'message': 'Monitoring already stopped'}
        if not state:
            message = 'Cleared stale monitoring state' if had_state else 'Monitoring is not running'
            return {'success': had_state, 'message': message}
        get_state_file().write_text('stop')

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        with _monitor_lock():
            if _read_text(get_owner_file()) != owner or _read_pid_record() != pid_record:
                return {'success': True, 'message': 'Monitoring stopped'}
        time.sleep(0.1)
    return {'success': True, 'message': 'Stop signal sent; waiting for the current scrape to finish'}
