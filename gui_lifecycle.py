"""Offline-only candidate lifecycle primitives. No Tk/Win32/game imports."""
from threading import Event, Lock, get_ident
from time import monotonic

class IdleWake:
    """One wake edge suffices: request flags persist until worker observes them."""
    def __init__(self):
        self._wake = Event()
        self._exit = Event()
    def before_cycle(self):
        # Clear BEFORE reading persistent flags, never clear immediately before wait.
        self._wake.clear()
        return not self._exit.is_set()
    def notify(self):
        # Caller must publish persistent request state first.
        self._wake.set()
    def request_exit(self):
        self._exit.set()
        self.notify()
    def wait(self, timeout=1.0):
        # Keep periodic housekeeping at original 1s fallback.
        return self._wake.wait(timeout)

class OverlayCloseLatch:
    """Close-before-HWND publication handshake; never joins from Tk."""
    def __init__(self):
        self._lock = Lock()
        self._closing = False
        self._window = None
    def publish(self, hwnd):
        # Called from Win32 owner immediately after creation.
        # False => owner must destroy its own window, then return without PumpMessages.
        with self._lock:
            if self._closing:
                return False
            self._window = hwnd
            return True
    def request(self):
        # Return handle for asynchronous WM_CLOSE; no handle is NOT proof of thread exit.
        with self._lock:
            self._closing = True
            return self._window
    def destroyed(self, hwnd):
        with self._lock:
            if self._window == hwnd:
                self._window = None
            self._closing = True

class IdleClose:
    """Owner-thread coordinator; injectable adapters, no process control.

    prepare_idle must atomically verify independently idle and seal new starts.
    It returns False if active/unknown, leaving existing manual stop intact.
    request_engine_exit and begin_cleanup must only signal, not block/join.
    All liveness checks must be nonblocking. Hooks must be owner-thread safe.
    """
    def __init__(self, *, prepare_idle, request_engine_exit, engine_alive,
                 begin_cleanup, cleanup_alive, schedule, report, destroy,
                 clock=monotonic, timeout=3.0, poll_ms=25):
        if not (0 < timeout <= 30 and 1 <= poll_ms <= 250):
            raise ValueError('bad close timing')
        self.prepare_idle = prepare_idle
        self.request_engine_exit = request_engine_exit
        self.engine_alive = engine_alive
        self.begin_cleanup = begin_cleanup
        self.cleanup_alive = cleanup_alive
        self.schedule = schedule
        self.report = report
        self.destroy = destroy
        self.clock = clock
        self.timeout = timeout
        self.poll_ms = poll_ms
        self.owner = get_ident()
        self.state = 'open'
        self._deadline = None
        self._pending = False
        self._cleanup_started = False
    def _owner_only(self):
        if get_ident() != self.owner:
            raise RuntimeError('close coordinator must execute on UI owner')
    def request(self):
        self._owner_only()
        if self.state == 'destroyed':
            return self.state
        if self.state == 'failed':
            return self.state # an unknown cleanup failure is not a retryable action
        if self.state in ('stopping_engine','stopping_resources'):
            return self.state
        if self.state == 'timed_out':
            # Repeated close may recheck liveness only; never signal or clean twice.
            self._deadline = self.clock()+self.timeout
            self.state = 'stopping_resources' if self._cleanup_started else 'stopping_engine'
            self._poll()
            return self.state
        try:
            if not self.prepare_idle():
                self.report('Close deferred: assist active or idle not independently confirmed')
                return self.state
            self.state = 'stopping_engine'
            self._deadline = self.clock()+self.timeout
            self.request_engine_exit()
            self._poll()
        except Exception as exc:
            self._failed(exc)
        return self.state
    def _failed(self, exc):
        self.state = 'failed'
        self.report('Close failed: '+type(exc).__name__+'; window retained')
    def _later(self):
        if not self._pending:
            self._pending=True
            self.schedule(self.poll_ms,self._scheduled)
    def _scheduled(self):
        self._owner_only()
        self._pending=False
        if self.state in ('stopping_engine','stopping_resources'):
            self._poll()
    def _poll(self):
        self._owner_only()
        try:
            if self.state == 'stopping_engine' and not self.engine_alive():
                self.state = 'stopping_resources'
                self._cleanup_started = True
                self.begin_cleanup()
            if self.state == 'stopping_resources' and not self.cleanup_alive():
                self.destroy()
                self.state = 'destroyed'
                return
            if self.clock() >= self._deadline:
                self.state = 'timed_out'
                self.report('Close timed out; window retained. Retry only after workers exit.')
                return
            self._later()
        except Exception as exc:
            self._failed(exc)
