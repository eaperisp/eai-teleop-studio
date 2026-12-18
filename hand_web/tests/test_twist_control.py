import ast
import copy
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hand_web.core.twist_control import TwistSession, resolve_poses
from teleop.utils.twist_client import TwistClient

READY = [.17, .88, .25, 1., 1., 1.]
TWIST = [.59, .76, .42, 1., 1., 1.]
class Poses:
    def list(self, device):
        return {'poses': [{'name_en': 'pre ning', 'positions': READY}, {'name_en': 'ning', 'positions': TWIST}]}
class Hand:
    def __init__(self):
        self.owner = None
        self.commands = []
        self.fail = False
        self.durations = []
    def status(self):
        return {'connected': True, 'device_id': 'brainco_revo2', 'transport': 'modbus', 'hands': {'left': {'online': True, 'positions': self.commands[-1] if self.commands else [0.]*6}}}
    def acquire_control(self, owner):
        if self.owner: raise RuntimeError('busy')
        self.owner = owner
    def release_control(self, owner): self.owner = None
    def stop(self, source): pass
    def command(self, payload):
        if self.fail: raise OSError('disconnected')
        assert payload['side'] == 'left' and payload['source'] == self.owner
        self.commands.append(payload['positions'])
        self.durations.append(payload['duration_ms'])

class SessionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.hand = Hand()
        self.session = TwistSession(self.hand, Poses(), clock=lambda: self.now, watchdog=False)
        self.token = self.session.start()['token']
    def update(self, pressed): return self.session.update({'token': self.token, 'pressed': pressed})
    def test_matches_working_manual_preset_duration(self):
        self.update(True); self.update(False)
        self.assertEqual(self.hand.durations, [500, 500, 500])
        self.assertEqual(self.hand.commands, [READY, TWIST, READY])

    def test_hold_release_and_repeat(self):
        self.assertEqual(self.hand.commands, [READY])
        self.update(True); self.update(True); self.update(False); self.update(True); self.update(False)
        self.assertEqual(self.hand.commands, [READY, TWIST, READY, TWIST, READY])
    def test_heartbeat_expiry_restores_and_unlocks(self):
        self.update(True); self.now = 1.01; self.session.expire()
        self.assertEqual(self.hand.commands[-1], READY)
        self.assertIsNone(self.hand.owner)
        with self.assertRaises(ValueError): self.update(True)
    def test_expired_update_cannot_extend_session(self):
        self.update(True); self.now = 1.01
        with self.assertRaises(ValueError): self.update(True)
        self.assertEqual(self.hand.commands[-1], READY)
    def test_stop_restores_and_wrong_token_rejected(self):
        self.update(True)
        with self.assertRaises(ValueError): self.session.stop({'token':'wrong'})
        self.session.stop({'token':self.token})
        self.assertEqual(self.hand.commands[-1], READY)
        self.assertIsNone(self.hand.owner)
    def test_duplicate_start_rejected(self):
        with self.assertRaises(ValueError): self.session.start()
    def test_failure_does_not_acknowledge_target(self):
        self.hand.fail=True
        with self.assertRaises(OSError): self.update(True)
        self.assertEqual(self.session.active, 'ready')
    def test_watchdog_latches_failure_without_infinite_motion_retry(self):
        self.update(True); self.hand.fail=True; self.now=2
        self.session.expire()
        self.assertIsNone(self.hand.owner)
        self.assertIsNone(self.session.token)
        self.assertIn('disconnected', self.session.error)
        count=len(self.hand.commands)
        self.hand.fail=False; self.session.expire()
        self.assertEqual(len(self.hand.commands), count)

    def test_invalid_boolean_rejected(self):
        with self.assertRaises(ValueError): self.update('false')
    def test_missing_duplicate_and_invalid_presets(self):
        for poses in [[], [{'name_en':'pre ning','positions':READY}]*2, [{'name_en':'pre ning','positions':[float('nan')]*6}]]:
            with self.assertRaises(ValueError): resolve_poses(SimpleNamespace(list=lambda device:{'poses':poses}))

class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.hand = Hand()
        self.actual = READY[:]
        self.states = ['MotorState.Idle'] * 6
        self.hand.status = lambda: {'connected':True,'device_id':'brainco_revo2','transport':'modbus',
            'hands':{'left':{'online':True,'positions':self.actual[:],'motor_states':self.states[:]}}}
        def sleep(seconds): self.now += seconds
        self.session=TwistSession(self.hand,Poses(),clock=lambda:self.now,sleep=sleep,watchdog=False)
    def test_stuck_startup_is_rejected_after_two_retries(self):
        self.actual[2]=.206;self.actual[5]=.519
        with self.assertRaisesRegex(RuntimeError,'食指.*小指'):
            self.session.start()
        self.assertEqual(len(self.hand.commands),3)
        self.assertIsNone(self.hand.owner)
        self.assertIsNone(self.session.token)
        self.assertFalse(self.session.last_feedback['reached'])
    def test_transient_dropped_command_recovers(self):
        self.actual[5]=.5
        send=self.hand.command
        def command(payload):
            send(payload)
            if len(self.hand.commands)==2:self.actual[:]=payload['positions']
        self.hand.command=command
        result=self.session.start()
        self.assertTrue(result['reached'])
        self.assertEqual(len(self.hand.commands),2)
    def test_stall_is_not_retried(self):
        self.actual[5]=.5;self.states[5]='MotorState.Stall'
        with self.assertRaises(RuntimeError):self.session.start()
        self.assertEqual(len(self.hand.commands),1)
    def test_trigger_toggles_do_not_hide_constant_pinky_failure(self):
        token=self.session.start()['token'];self.actual[5]=.519
        with self.assertRaisesRegex(RuntimeError,'小指'):
            for k in range(12):
                self.now+=.3
                pressed=k%2==0
                self.actual[:3]=(TWIST if pressed else READY)[:3]
                self.session.update({'token':token,'pressed':pressed})
        self.assertIsNone(self.session.token)
    def test_missing_feedback_cannot_be_acknowledged(self):
        self.actual=[]
        with self.assertRaisesRegex(RuntimeError,'反馈失效'):self.session.start()
        self.assertIsNone(self.hand.owner)
    def test_initial_connect_retries_same_port_without_scanning(self):
        original=self.hand.status;attempts=[]
        self.hand.status=lambda: original() if len(attempts)>=2 else {'connected':False}
        def connect(payload):
            attempts.append(payload)
            if len(attempts)==1:raise OSError('booting')
        self.hand.connect=connect
        self.assertTrue(self.session.start()['reached'])
        self.assertEqual(len(attempts),2)
        self.assertTrue(all(x['options']['strict_port'] for x in attempts))
    def test_wrong_hand_is_rejected(self):
        original=self.hand.status
        self.hand.status=lambda:{**original(),'device':{'hand_type':'HandType.Right'}}
        with self.assertRaisesRegex(ValueError,'不是左手'):self.session.start()
        self.assertEqual(self.hand.commands,[])

class ClientTests(unittest.TestCase):
    def test_http_hold_release_stale_and_shutdown(self):
        hand = Hand(); session = TwistSession(hand, Poses())
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                action=self.path.rsplit('/',1)[-1]
                try:
                    data=session.start() if action=='start' else getattr(session,action)(payload)
                    self.send_response(200)
                except Exception as exc:
                    data={'ok':False,'error':str(exc)}; self.send_response(400)
                self.end_headers(); self.wfile.write(json.dumps(data).encode())
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        client=TwistClient('http://127.0.0.1:'+str(server.server_port))
        def wait_pose(pose):
            end=time.monotonic()+1
            while time.monotonic()<end:
                if hand.commands and hand.commands[-1]==pose: return
                time.sleep(.01)
            self.fail(f'Expected {pose}; got {hand.commands}')
        try:
            client.start(); wait_pose(READY)
            client.update(SimpleNamespace(motion_data_ready=True,left_ctrl_trigger=True)); wait_pose(TWIST)
            self.assertEqual(client.snapshot()[1],TWIST)
            client.update(SimpleNamespace(motion_data_ready=True,left_ctrl_trigger=False)); wait_pose(READY)
            client.update(SimpleNamespace(motion_data_ready=True,left_ctrl_trigger=True)); wait_pose(TWIST)
            client.update(SimpleNamespace(motion_data_ready=False,left_ctrl_trigger=True)); wait_pose(READY)
            client.update(SimpleNamespace(motion_data_ready=True,left_ctrl_trigger=True)); wait_pose(TWIST)
            wait_pose(READY)  # no more main-loop updates: client freshness timeout
            client.update(SimpleNamespace(motion_data_ready=True,left_ctrl_trigger=True)); wait_pose(TWIST)
            client.close(); wait_pose(READY)
            self.assertIsNone(hand.owner)
        finally:
            client.close(); server.shutdown(); server.server_close(); session.close()

class MotorTests(unittest.TestCase):
    def test_mode_reserves_left_buttons_and_off_preserves_existing(self):
        path=Path(__file__).resolve().parents[2]/'teleop/teleop_hand_and_arm.py'
        tree=ast.parse(path.read_text(encoding='utf-8'))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='MotorButtonController')
        ns={}; exec(compile(ast.Module(body=[cls],type_ignores=[]),str(path),'exec'),ns)
        motor=ns['MotorButtonController'](True,'unused'); motor._send=lambda action:True
        data=SimpleNamespace(left_ctrl_trigger=True,right_ctrl_trigger=False,left_ctrl_squeeze=False,right_ctrl_squeeze=False)
        motor.update(data); self.assertEqual(motor.active_action,'left')
        motor.right_only=True;motor.update(data);self.assertEqual(motor.active_action,'stop')
        data.right_ctrl_trigger=True;motor.update(data);self.assertEqual(motor.active_action,'left')
        data.right_ctrl_trigger=False;data.right_ctrl_squeeze=True;motor.update(data);self.assertEqual(motor.active_action,'right')

class CalibrationTests(unittest.TestCase):
    def test_calibration_reads_stable_feedback_without_motion_replay(self):
        from unittest.mock import patch, Mock
        from teleop.robot_control.devices.brainco.modbus_transport import BraincoModbusTransport
        with patch.object(BraincoModbusTransport, '_load_sdk'):
            transport=BraincoModbusTransport(side='left',slave_id=126)
        transport._connected=True
        transport._client=Mock()
        transport._client.get_motor_status.return_value=SimpleNamespace(positions=[50]*6,speeds=[0]*6,currents=[0]*6,states=['Idle']*6)
        with patch('teleop.robot_control.devices.brainco.modbus_transport.time.sleep'):
            self.assertTrue(transport.calibrate()['ok'])
        transport._client.calibrate_position.assert_called_once_with(126)
        transport._client.set_finger_positions_and_durations.assert_not_called()
        self.assertEqual(transport._targets,[.05]*6)
    def test_calibration_refuses_active_control_and_unlocks_after_failure(self):
        from unittest.mock import Mock
        from hand_web.core.service import HandControlService
        service=HandControlService.__new__(HandControlService)
        service._lock=threading.RLock();service._control_owner='pico_twist'
        service._device_id='brainco_revo2';service._transport='modbus'
        service._adapter=Mock();service._log=Mock()
        with self.assertRaisesRegex(RuntimeError,'退出遥操'):service.calibrate()
        service._adapter.calibrate.assert_not_called()
        service._control_owner=None
        service._adapter.calibrate.side_effect=RuntimeError('failed')
        with self.assertRaisesRegex(RuntimeError,'failed'):service.calibrate()
        self.assertIsNone(service._control_owner)
    def test_client_surfaces_specific_joint_error(self):
        import io, urllib.error
        from unittest.mock import patch
        error=urllib.error.HTTPError('http://local',409,'Conflict',{},io.BytesIO(json.dumps({'error':'小指未到位'}).encode()))
        with patch('urllib.request.urlopen',side_effect=error):
            with self.assertRaisesRegex(RuntimeError,'小指未到位'):TwistClient()._request('start',{})

class ConfigTests(unittest.TestCase):
    def test_flag_validation_and_command(self):
        from teleop_web.server import validate_device, build_command, validate_task, ValidationError
        raw={'arm':'H2','left_ee':'rubber','right_ee':'motor','input_mode':'controller'}
        task=validate_task({'name':'twist_test','description':'test','instruction':'Twist the switch'})
        self.assertNotIn('--twist-switch-mode',build_command(validate_device(raw),task,Path('/tmp/test')))
        raw['twist_switch_mode']=True
        self.assertIn('--twist-switch-mode',build_command(validate_device(raw),task,Path('/tmp/test')))
        for change in [{'input_mode':'hand'},{'left_ee':'motor'},{'left_ee':'brainco'},{'right_ee':'brainco'}]:
            with self.assertRaises(ValidationError): validate_device({**raw,**change})

if __name__ == '__main__': unittest.main()
