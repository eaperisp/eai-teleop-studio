"""Exclusive hold-to-twist session with a server-side heartbeat watchdog."""
import math
import threading
import time
import uuid


def resolve_poses(store):
    poses = store.list('brainco_revo2')['poses']
    result = {}
    for key, english, chinese in [('ready', 'pre ning', '准备拧'), ('twist', 'ning', '拧')]:
        matches = [p for p in poses if p.get('name_en', '').strip().lower() == english]
        if not matches:
            matches = [p for p in poses if p.get('description_zh', '').strip() == chinese]
        if len(matches) != 1:
            raise ValueError(f'需要唯一的手部预设：{chinese} ({english})')
        values = matches[0]['positions']
        if len(values) != 6 or any(not math.isfinite(float(v)) or not 0 <= float(v) <= 1 for v in values):
            raise ValueError(f'手部预设关节值无效：{english}')
        result[key] = list(values)
    return result


class TwistSession:
    OWNER = 'pico_twist'
    TIMEOUT = 1.0
    POSE_DURATION_MS = 500
    SETTLE_SECONDS = 0.9
    MAX_RETRIES = 2
    TOLERANCE = 0.025
    JOINT_NAMES = ('拇指屈伸', '拇指外展', '食指', '中指', '无名指', '小指')

    def __init__(self, service, poses, clock=time.monotonic, watchdog=True, sleep=time.sleep):
        self.service, self.poses, self.clock, self.sleep = service, poses, clock, sleep
        self.lock = threading.RLock()
        self.token = None
        self.targets = {}
        self.active = None
        self.deadline = 0
        self.error = ''
        self.last_feedback = {}
        self.joint_sent_at = [0.] * 6
        self.retries = [0] * 6
        self.closed = threading.Event()
        if watchdog:
            threading.Thread(target=self._watch, daemon=True, name='twist-watchdog').start()

    def status(self):
        # Startup may wait for hardware; status polling must remain responsive.
        return {'ok': True, 'active': self.token is not None, 'pose': self.active,
                'error': self.error, 'feedback': dict(self.last_feedback),
                'retries': list(self.retries), 'duration_ms': self.POSE_DURATION_MS}

    def _connect(self):
        status = self.service.status()
        if not status.get('connected'):
            for attempt in range(3):
                try:
                    self.service.connect({'device_id': 'brainco_revo2', 'transport': 'modbus',
                                          'options': {'side': 'left', 'strict_port': True}})
                    status = self.service.status()
                    if status.get('connected'):
                        break
                except Exception:
                    if attempt == 2:
                        raise
                self.sleep(0.3)
        if (status.get('device_id') != 'brainco_revo2' or status.get('transport') != 'modbus'
                or not status.get('hands', {}).get('left', {}).get('online')):
            raise ValueError('请连接在线的左侧 Revo2；检查供电和固定 USB 串口')
        hand_type = status.get('device', {}).get('hand_type', '')
        if hand_type and 'left' not in hand_type.lower():
            raise ValueError('连接的设备不是左手，停止拧开关控制')

    def start(self):
        with self.lock:
            if self.token:
                raise ValueError('拧开关模式已有遥操会话')
            self.targets = resolve_poses(self.poses)
            self.error = ''
            try:
                self._connect()
                self.service.acquire_control(self.OWNER)
                self.token = uuid.uuid4().hex
                self.active = None
                self._apply('ready')
                self._wait_until_reached()
                self.deadline = self.clock() + self.TIMEOUT
                return {'ok': True, 'token': self.token, **self.last_feedback}
            except Exception as exc:
                self._fault(exc)
                raise

    def update(self, payload):
        with self.lock:
            if not self.token or payload.get('token') != self.token:
                raise ValueError(self.error or '拧开关会话已失效，请退出后重新进入遥操')
            if self.clock() >= self.deadline:
                self._finish()
                raise ValueError('拧开关会话心跳超时，请重新进入遥操')
            if type(payload.get('pressed')) is not bool:
                raise ValueError('pressed 必须为布尔值')
            try:
                self._apply('twist' if payload['pressed'] else 'ready')
                feedback = self._feedback()
                self.deadline = self.clock() + self.TIMEOUT
                return {'ok': True, **feedback}
            except Exception as exc:
                self._fault(exc)
                raise

    def stop(self, payload=None):
        with self.lock:
            if self.token and payload is not None and payload.get('token') != self.token:
                raise ValueError('拧开关会话不匹配')
            self._finish()
            return {'ok': True}

    def _send(self, pose):
        self.service.command({'side': 'left', 'positions': self.targets[pose],
                              'duration_ms': self.POSE_DURATION_MS, 'source': self.OWNER})

    def _apply(self, pose):
        if self.active != pose:
            previous = self.targets.get(self.active)
            self._send(pose)
            now = self.clock()
            for i, target in enumerate(self.targets[pose]):
                # Constant fingers retain their deadlines across trigger toggles.
                if previous is None or target != previous[i]:
                    self.joint_sent_at[i], self.retries[i] = now, 0
            self.active = pose

    def _feedback(self):
        status = self.service.status()
        hand = status.get('hands', {}).get('left', {})
        positions = list(hand.get('positions') or [])
        if (not status.get('connected') or not hand.get('online') or len(positions) != 6
                or any(not math.isfinite(float(v)) for v in positions)):
            raise RuntimeError(status.get('error') or '左手反馈失效；请检查连接后重新进入遥操')
        targets = self.targets[self.active]
        missing = [i for i in range(6) if abs(positions[i] - targets[i]) > self.TOLERANCE]
        self.last_feedback = {'pose': self.active, 'positions': positions, 'targets': targets,
                              'reached': not missing, 'unreached_joints': [self.JOINT_NAMES[i] for i in missing]}
        now = self.clock()
        overdue = [i for i in missing if now - self.joint_sent_at[i] >= self.SETTLE_SECONDS]
        if overdue:
            states = hand.get('motor_states') or []
            stalled = [i for i in overdue if i < len(states) and 'stall' in str(states[i]).lower()]
            exhausted = [i for i in overdue if self.retries[i] >= self.MAX_RETRIES]
            if stalled or exhausted:
                detail = '；'.join(f'{self.JOINT_NAMES[i]}目标{targets[i]:.0%}/实际{positions[i]:.1%}' for i in overdue)
                raise RuntimeError(f'灵巧手未到位：{detail}。已停止控制；清空手指周围后做位置校准，再重新进入遥操。')
            # Retry at most twice; never raise force/current or silently recalibrate.
            self._send(self.active)
            for i in overdue:
                self.retries[i] += 1
                self.joint_sent_at[i] = now
        return dict(self.last_feedback)

    def _wait_until_reached(self):
        while not self._feedback()['reached']:
            self.sleep(0.05)

    def _fault(self, exc):
        self.error = str(exc)
        if self.token:
            try:
                self.service.stop(source=self.OWNER)
            except Exception as stop_exc:
                self.error += f'；停止确认失败：{stop_exc}'
            finally:
                self.service.release_control(self.OWNER)
                self.token = None
        logger = getattr(self.service, 'logger', None)
        if logger:
            logger.write('error', 'twist feedback fault', error=self.error, feedback=self.last_feedback)

    def _finish(self):
        if self.token:
            try:
                self._apply('ready')
                self._wait_until_reached()
                self.service.release_control(self.OWNER)
                self.token = None
            except Exception as exc:
                self._fault(exc)
                raise

    def expire(self):
        with self.lock:
            if self.token and self.clock() >= self.deadline:
                try:
                    self._finish()
                except Exception:
                    pass  # _finish records the fault and releases control.

    def _watch(self):
        while not self.closed.wait(0.05):
            self.expire()

    def close(self):
        self.closed.set()
        self.stop()
