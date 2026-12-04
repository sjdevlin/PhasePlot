"""Exercise the wire protocol without importing optional imaging hardware."""
import importlib.util
from pathlib import Path
import sys
from threading import RLock
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

services_stub = ModuleType('services')
services_stub.Logger = Mock
services_stub.AppConfig = Mock
spec = importlib.util.spec_from_file_location(
    'annealer_serial_under_test',
    Path(__file__).resolve().parents[1] / 'hardware/annealer_controller.py',
)
controller_module = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, services=services_stub):
    spec.loader.exec_module(controller_module)


class Wire:
    """Virtual serial port with replies scheduled relative to each write."""
    def __init__(self, replies):
        self.replies = iter(replies)
        self.now = 0.0
        self.timeout = 2.0
        self.is_open = True
        self.pending = []
        self.buffer = b''
        self.writes = []
        self.discarded = b''
        self.read_error = False

    def arrive(self):
        while self.pending and self.pending[0][0] <= self.now:
            _, data = self.pending.pop(0)
            self.buffer += data

    @property
    def in_waiting(self):
        self.arrive()
        return len(self.buffer)

    def reset_input_buffer(self):
        self.arrive()
        self.discarded += self.buffer
        self.buffer = b''

    def write(self, data):
        self.writes.append((self.now, data))
        for delay, reply in next(self.replies):
            self.pending.append((self.now + delay, reply))
        self.pending.sort()

    def read(self, count=1):
        end = self.now + self.timeout
        result = b''
        while len(result) < count:
            self.arrive()
            if self.buffer:
                n = min(count - len(result), len(self.buffer))
                result += self.buffer[:n]
                self.buffer = self.buffer[n:]
            elif self.pending and self.pending[0][0] <= end:
                self.now = self.pending[0][0]
            else:
                self.now = end
                break
        return result

    def readline(self):
        if self.read_error:
            self.read_error = False
            raise controller_module.SerialException('read failure')
        # Approximate pyserial's total timeout for a complete line.
        end = self.now + self.timeout
        result = b''
        original_timeout = self.timeout
        try:
            while self.now < end:
                self.timeout = end - self.now
                byte = self.read()
                result += byte
                if not byte or byte == b'\n':
                    break
        finally:
            self.timeout = original_timeout
        return result


class AnnealerSerialTests(unittest.TestCase):
    def controller(self, replies):
        c = object.__new__(controller_module.AnnealerController)
        c.logger = Mock()
        c._serial_lock = RLock()
        c._needs_resync = False
        c.annealer_timeout = 2
        c.annealer_serial_delay = .1
        c.annealer_retries = 2
        c.celsius_multiplier = .01
        c.annealer_get_temp = 'T'
        c.annealer_get_serial_number = 'N'
        c.annealer_set_serial_number = 'S'
        c.annealer_get_address = 'A'
        c.annealer_heat = 'H'
        c.annealer_zero_all_wells = 'Z'
        c.ser = Wire(replies)
        self.enterContext(patch.object(controller_module, 'monotonic', lambda: c.ser.now))
        self.enterContext(patch.object(controller_module, 'sleep', lambda t: setattr(c.ser, 'now', c.ser.now + t)))
        return c

    def test_late_temperature_is_drained_before_heat_after_exhaustion(self):
        c = self.controller([[(2.5, b'2500\n')], [(0, b'H 1 20\n')]])
        c.annealer_retries = 1
        self.assertIsNone(c.get_temperature_celsius('sensor'))
        self.assertTrue(c.apply_heat(1, 20))
        self.assertGreaterEqual(c.ser.writes[1][0], 4.5)
        self.assertEqual(c.ser.timeout, 2)
        self.assertFalse(c._needs_resync)

    def test_unterminated_integer_is_not_accepted_as_temperature(self):
        c = self.controller([[(0, b'25')], [(0, b'2500\n')]])
        self.assertEqual(c.get_temperature_celsius('sensor', 0), 25)
        self.assertEqual(len(c.ser.writes), 2)

    def test_empty_timeout_is_logged_without_integer_conversion_error(self):
        c = self.controller([[], [(0, b'2500\n')]])
        self.assertEqual(c.get_temperature_celsius('sensor', 0), 25)
        self.assertIn('Timeout or incomplete response', str(c.logger.warning.call_args_list))

    def test_all_commands_recover_after_invalid_response(self):
        cases = [
            (lambda c: c.get_temperature_celsius('sensor', 0), b'2500\n', 25),
            (lambda c: c.get_serial_number(), b'123\n', 123),
            (lambda c: c.set_serial_number(123), b'123\n', True),
            (lambda c: c.get_sensors(2), b'one*two\n', ['one', 'two']),
            (lambda c: c.apply_heat(1, 20), b'H 1 20\n', True),
            (lambda c: c.zero_all_wells(), b'Z\n', True),
        ]
        for action, reply, expected in cases:
            with self.subTest(reply=reply):
                c = self.controller([[(0, b'bad\n'), (.5, b'2500\n')], [(0, reply)]])
                self.assertEqual(action(c), expected)
                self.assertGreaterEqual(c.ser.writes[1][0], 2.5)

    def test_read_exception_uses_recovery(self):
        c = self.controller([[(.5, b'2500\n')], [(0, b'Z\n')]])
        c.ser.read_error = True
        self.assertTrue(c.zero_all_wells())
        self.assertGreaterEqual(c.ser.writes[1][0], 2.5)

    def test_continuous_data_aborts_recovery_without_writing(self):
        c = self.controller([[(0, b'bad\n')] + [(i / 2, b'x') for i in range(1, 30)]])
        self.assertIsNone(c.zero_all_wells())
        self.assertEqual(len(c.ser.writes), 1)
        self.assertTrue(c._needs_resync)
        self.assertEqual(c.ser.timeout, 2)
        self.assertLess(c.ser.now, 7)

    def test_buffered_stale_integer_is_discarded_before_serial_query(self):
        c = self.controller([[(0, b'123\n')]])
        c.ser.buffer = b'2500\n'
        self.assertEqual(c.get_serial_number(), 123)
        self.assertEqual(c.ser.discarded, b'2500\n')

    def test_temperature_calibration_and_partial_address_return_are_preserved(self):
        c = self.controller([[(0, b'2500\n')], [(0, b'one\n')], [(0, b'two\n')]])
        self.assertAlmostEqual(c.get_temperature_celsius('sensor', 2), 25.02)
        self.assertEqual(c.get_sensors(2), ['two'])


if __name__ == '__main__':
    unittest.main()
