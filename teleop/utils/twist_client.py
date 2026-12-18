"""Nonblocking Pico left-trigger client; networking never blocks arm control."""
import json
import threading
import time
import urllib.request
import urllib.error


class TwistClient:
    def __init__(self, url='http://127.0.0.1:18089', logger=None):
        self.url, self.logger = url.rstrip('/'), logger
        self.token = None
        self.lock = threading.Lock()
        self.pressed = False
        self.updated_at = 0
        self.positions, self.targets = [], []
        self.error = ''
        self.closed = threading.Event()
        self.wake = threading.Event()
        self.thread = None

    def _request(self, action, payload):
        request = urllib.request.Request(self.url + '/api/twist/' + action,
            data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        try:
            timeout = 15.0 if action == 'start' else (4.0 if action == 'stop' else 0.4)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                detail = json.load(exc).get('error', str(exc))
            except (ValueError, AttributeError):
                detail = str(exc)
            raise RuntimeError(detail) from exc
        if not data.get('ok'):
            raise RuntimeError(data.get('error', 'Twist request failed'))
        return data

    def start(self):
        data = self._request('start', {})
        self.token = data['token']
        self._feedback(data)
        self.thread = threading.Thread(target=self._run, daemon=True, name='pico-twist')
        self.thread.start()

    def update(self, tele_data):
        pressed = bool(tele_data.motion_data_ready and tele_data.left_ctrl_trigger)
        with self.lock:
            changed = pressed != self.pressed
            self.pressed, self.updated_at = pressed, time.monotonic()
        if changed:
            self.wake.set()

    def _feedback(self, data):
        with self.lock:
            self.positions = list(data.get('positions') or [])
            self.targets = list(data.get('targets') or [])

    def snapshot(self):
        with self.lock:
            return list(self.positions), list(self.targets)

    def _run(self):
        try:
            while not self.closed.is_set():
                with self.lock:
                    pressed = self.pressed and time.monotonic() - self.updated_at < 0.5
                self._feedback(self._request('update', {'token': self.token, 'pressed': bool(pressed)}))
                self.wake.wait(0.1)
                self.wake.clear()
        except Exception as exc:
            self.error = str(exc)
            if self.logger:
                self.logger.error(f'拧开关控制中断，停止遥操：{exc}')
        finally:
            try:
                self._request('stop', {'token': self.token})
            except Exception:
                pass  # The server watchdog also returns to the ready pose.

    def close(self):
        self.closed.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=4.5)
