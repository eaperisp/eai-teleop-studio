"""Dual-hand routing tests with fake adapters only."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from hand_web.core.service import HandControlService
from hand_web.core.arm_sessions import ArmHandSessions

class Adapter:
    def connect(self, transport, options):
        self.connected = True
        self.transport, self.options = transport, options
        self.commands = []
        return {'ok': True, 'port': options.get('port')}
    def status(self):
        return {'connected': self.connected, 'hands': {self.options.get('side','left'): {'positions':[0]*6}}, 'port':self.options.get('port')}
    def command(self, side, positions, duration_ms):
        self.commands.append((side,positions))
        return {'ok':True,'side':side}
    def disconnect(self):
        self.connected = False
        return {'ok':True}

class ArmSessionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch = patch('hand_web.core.service.adapter_class', return_value=Adapter)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.primary = HandControlService(Path(self.tmp.name)/'config.json')
        self.primary.connect({'device_id':'brainco_revo2','transport':'modbus','options':{'side':'left','port':'/tmp/left-port'}})
        self.left_adapter = self.primary._adapter
        self.sessions = ArmHandSessions(self.primary)
        self.addCleanup(self.sessions.close)
        self.addCleanup(self.primary.close)

    def test_reuse_only_correct_side(self):
        self.assertTrue(self.sessions.connect('left',{'device_id':'brainco_revo2'})['reused'])
        self.assertFalse(self.sessions.status('right')['connected'])
        self.assertTrue(self.left_adapter.connected)

    def test_mixed_devices_remain_connected_and_commands_route_by_side(self):
        self.sessions.connect('right',{'device_id':'inspire_dfx','transport':'dds'})
        self.assertTrue(self.left_adapter.connected)
        self.assertEqual(self.sessions.status('left')['device_id'],'brainco_revo2')
        self.assertEqual(self.sessions.status('right')['device_id'],'inspire_dfx')
        self.sessions.command('left',{'positions':[.1]*6})
        self.sessions.command('right',{'positions':[.2]*6})
        self.assertEqual(self.left_adapter.commands,[('left',[.1]*6)])
        self.assertEqual(self.sessions.sessions['right']._adapter.commands,[('right',[.2]*6)])

    def test_second_serial_hand_requires_separate_explicit_port(self):
        for options in ({},{'port':'/tmp/left-port'}):
            with self.assertRaises(RuntimeError):
                self.sessions.connect('right',{'device_id':'brainco_revo2','transport':'modbus','options':options})
        self.sessions.connect('right',{'device_id':'brainco_revo2','transport':'modbus','options':{'port':'/tmp/right-port','slave_id':127}})
        self.assertTrue(self.left_adapter.connected)
        self.assertTrue(self.sessions.status('right')['connected'])

    def test_vision_control_is_not_overridden(self):
        self.primary.acquire_control('vision')
        with self.assertRaises(RuntimeError):
            self.sessions.connect('right',{'device_id':'inspire_dfx'})
        with self.assertRaises(RuntimeError):
            self.sessions.command('left',{'positions':[.1]*6})
        self.primary.release_control('vision')
        self.assertFalse(self.left_adapter.commands)

class StrictPortTest(unittest.TestCase):
    def test_explicit_secondary_port_never_falls_back_to_primary_bus(self):
        from teleop.robot_control.devices.brainco.modbus_transport import BraincoModbusTransport
        with patch.object(BraincoModbusTransport, '_load_sdk'):
            transport = BraincoModbusTransport(port='/tmp/right-port',side='right',strict_port=True)
        transport._library = object()
        from unittest.mock import Mock
        transport._open_modbus = Mock(side_effect=RuntimeError('not present'))
        with patch.object(transport,'available_ports',return_value=['/tmp/left-port']):
            with self.assertRaises(RuntimeError):
                transport.connect()
        self.assertEqual(transport._open_modbus.call_count,1)
        self.assertEqual(transport._open_modbus.call_args.kwargs['port_name'],'/tmp/right-port')
