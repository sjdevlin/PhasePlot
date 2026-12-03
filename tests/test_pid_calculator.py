import unittest

from services.pid_calculator import PIDCalculator


class PIDAntiWindupTests(unittest.TestCase):
    def test_integral_retains_heat_at_and_above_target(self):
        pid = PIDCalculator(kp=10, ki=1, kd=0)
        pid.update(1, 5, output_limits=(0, 100))
        at_target, *_ = pid.update(0, 1, output_limits=(0, 100))
        above_target, *_ = pid.update(-0.1, 1, output_limits=(0, 100))
        self.assertEqual(at_target, 5)
        self.assertAlmostEqual(above_target, 3.9)

    def test_saturation_does_not_accumulate_further_in_either_direction(self):
        pid = PIDCalculator(kp=10, ki=1, kd=0)
        for _ in range(10):
            self.assertEqual(pid.update(20, 1, (0, 100))[0], 100)
        self.assertEqual(pid.integral, 0)
        for _ in range(10):
            self.assertEqual(pid.update(-20, 1, (0, 100))[0], 0)
        self.assertEqual(pid.integral, 0)

    def test_integral_can_unwind_while_output_is_saturated(self):
        pid = PIDCalculator(kp=10, ki=1, kd=0)
        pid.integral = 400
        output, *_ = pid.update(-20, 1, (0, 100))
        self.assertEqual(output, 100)
        self.assertEqual(pid.integral, 380)


if __name__ == "__main__":
    unittest.main()
