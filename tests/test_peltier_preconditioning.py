from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from operators.temperature_operator import TemperatureOperator


class PeltierPreconditioningTests(unittest.TestCase):
    def setUp(self):
        self.op = object.__new__(TemperatureOperator)
        op = self.op
        op.app_config = {
            "max_heat_intensity": 200, "Peltier_initial_settle_minutes": 1 / 60,
            "Peltier_initial_soak_minutes": 2 / 60,
        }
        op.temperature_profile = SimpleNamespace(start_temp=15, end_temp=30)
        op.experiment = SimpleNamespace(id=1, sample=[SimpleNamespace(id=1, well_row="A", well_column=1)])
        op.annealer_parameters = SimpleNamespace(wells=[
            SimpleNamespace(well_row="A", well_column=1, active=True, sensor_address="sensor", calibration_factor=0),
        ])
        op.experiment.sample.append(SimpleNamespace(id=2, well_row="A", well_column=2))
        op.annealer_parameters.wells.append(
            SimpleNamespace(well_row="A", well_column=2, active=False, sensor_address=None)
        )
        op.sample_wells = op._active_sample_wells()
        op.result_set = SimpleNamespace(id=1)
        op.result_run = SimpleNamespace(status="Running", pid_kp=1, pid_ki=0, pid_kd=0)
        op.annealer_controller = Mock()
        op.peltier_controller = Mock()
        op.peltier_offset = -1.5
        op.plate_ready = Event()
        op.stop_event = Event()
        op.logger = Mock()
        op.db = Mock()
        op.error_callback = Mock()
        self.clock = 0

    def simulate(self, readings, action):
        self.op.annealer_controller.get_temperature_celsius.side_effect = readings

        def sleep(seconds):
            self.clock += seconds

        with patch("operators.temperature_operator.monotonic", lambda: self.clock), patch(
            "operators.temperature_operator.sleep", sleep
        ):
            action()

    def test_qualification_restarts_after_well_warms(self):
        self.simulate([16, 15, 15.1, 15, 14.9, 15], lambda: self.op._precondition_plate(1))
        self.assertEqual(self.clock, 5)
        self.assertEqual(self.op.annealer_controller.get_temperature_celsius.call_count, 6)
        self.op.peltier_controller.set_temperature.assert_called_once_with(13.5)
        self.op.annealer_controller.zero_all_wells.assert_called_once()
        self.op.annealer_controller.apply_heat.assert_not_called()

    def test_warm_well_can_keep_cooling_after_settling(self):
        self.simulate([16, 15.3, 15.2, 15, 14.9, 15], lambda: self.op._precondition_plate(1))
        self.assertEqual(self.clock, 5)
        self.op.annealer_controller.apply_heat.assert_not_called()

    def test_warm_well_fails_at_timeout_and_shuts_down(self):
        self.op.app_config["Peltier_initial_timeout_minutes"] = 4 / 60
        self.simulate([16] * 5, self.op.run)
        self.assertEqual(self.clock, 4)
        self.assertIn("Hottest well A1: 16.00 C", str(self.op.error_callback.call_args.args[1]))
        self.assertEqual(self.op.result_run.status, "Failed")
        self.assertTrue(self.op.stop_event.is_set())
        self.assertFalse(self.op.plate_ready.is_set())
        self.assertEqual(self.op.annealer_controller.zero_all_wells.call_count, 2)
        self.op.peltier_controller.set_status.assert_called_with("inactive")

    def test_invalid_reading_fails_during_settling(self):
        self.simulate([float("nan")], self.op.run)
        self.assertEqual(self.op.result_run.status, "Failed")
        self.op.peltier_controller.set_status.assert_called_with("inactive")
