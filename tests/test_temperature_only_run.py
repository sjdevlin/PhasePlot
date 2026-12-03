from threading import Lock
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from operators.result_run_operator import ResultRunOperator


class TemperatureOnlyRunTests(unittest.TestCase):
    def test_temperature_only_run_waits_at_each_target_without_imaging(self):
        db = Mock()
        db.get_number_result_runs_by_exp_and_set.return_value = 0
        db.add_result_run.side_effect = lambda run: setattr(db.get_result_run_by_id, "return_value", run) or 1
        experiment = SimpleNamespace(id=1, description="Test", sample=[SimpleNamespace(id=1)])
        result_set = SimpleNamespace(id=2, image_set_id=None)
        profile = SimpleNamespace(start_temp=15, end_temp=17, step_size=1, soak_time_seconds=0)
        sampled_targets = []
        with patch("operators.result_run_operator.AppConfig", return_value={}), patch(
            "operators.result_run_operator.Logger"
        ), patch.object(ResultRunOperator, "_setup_imaging") as setup:
            operator = ResultRunOperator(experiment, result_set, profile, db)
            operator.shared_lock = Lock()
            operator._capture_sample = Mock()

            def publish_reading(_seconds):
                target = operator.target_temperature[1]
                sampled_targets.append(target)
                operator.actual_temperature[1] = target
                operator.temperature_last_update[1] = monotonic()

            with patch("operators.result_run_operator.sleep", side_effect=publish_reading):
                operator.run()

        self.assertEqual(sampled_targets, [15, 16, 17])
        self.assertEqual(operator.result_run.status, "Complete")
        setup.assert_not_called()
        operator._capture_sample.assert_not_called()
        db.get_image_set_by_id.assert_not_called()
        db.update_result_run.assert_called_once_with(operator.result_run)


    def test_shared_soak_reports_out_of_band_well_instead_of_first_sample(self):
        operator = object.__new__(ResultRunOperator)
        operator.run_samples = [
            SimpleNamespace(id=1, well_row="A", well_column=1),
            SimpleNamespace(id=2, well_row="A", well_column=2),
        ]
        states = [(1, -1, 16, 16.001, 10), (2, -1, 16, 16.251, 10)]
        message = operator._describe_shared_soak(states, 600, .2)
        self.assertIn("shared soak 0/600s", message)
        self.assertIn("well A2 (sample 2)", message)
        self.assertIn("+0.251 C", message)
