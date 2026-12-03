import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "stack_quality", Path(__file__).resolve().parents[1] / "services/stack_quality.py"
)
quality = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quality)


class StackQualityTests(unittest.TestCase):
    def frames(self, peak=0.8, saturated=0, scores=(1, 4, 1), limit=65535):
        return [dict(maximum_intensity=peak * limit, intensity_limit=limit,
                     saturated_fraction=saturated, focus_score=score) for score in scores]

    def assess(self, frames=None, exposure=1000, gain=0, step=2, **config):
        return quality.assess_stack(
            self.frames() if frames is None else frames, 1, exposure, gain, step,
            dict(maxmimum_exposure_time=2000, minimum_exposure_time=100, **config))

    def test_accepts_bracketed_peak_and_correct_exposure(self):
        self.assertTrue(self.assess()["accepted"])

    def test_both_bit_depths_use_same_fraction(self):
        for limit in (255, 65535):
            result = self.assess(self.frames(peak=.5, limit=limit))
            self.assertEqual(result["exposure"], 1500)

    def test_exposure_is_capped_then_gain_increased(self):
        self.assertEqual(self.assess(self.frames(.01))["exposure"], 2000)
        self.assertEqual(self.assess(self.frames(.1), exposure=2000)["gain"], 3)
        result = self.assess(self.frames(.1), exposure=2000, gain=29.9)
        self.assertEqual(result["action"], "none")
        self.assertFalse(result["accepted"])

    def test_saturation_reduces_exposure_before_focus(self):
        result = self.assess(self.frames(1, .001, scores=(1, 2, 3)))
        self.assertEqual(result["exposure"], 500)
        self.assertEqual(result["action"], "exposure")
        self.assertEqual(result["shift"], 0)

    def test_saturation_at_minimum_exposure_reduces_gain(self):
        self.assertEqual(self.assess(self.frames(1, .01), exposure=100, gain=2)["gain"], 0)
        self.assertEqual(self.assess(self.frames(1, .01), exposure=100)["action"], "none")

    def test_black_frame_is_bounded_and_flat_focus_is_uncertain(self):
        result = self.assess(self.frames(0, scores=(0, 0, 0)))
        self.assertEqual(result["exposure"], 2000)
        self.assertEqual(result["focus"], ["uncertain"])

    def test_focus_direction_respects_negative_z_step(self):
        self.assertEqual(self.assess(self.frames(scores=(1, 2, 4)))["shift"], 2)
        self.assertEqual(self.assess(self.frames(scores=(4, 2, 1)))["shift"], -2)
        self.assertEqual(self.assess(self.frames(scores=(1, 2, 4)), step=-2)["shift"], -2)

    def test_conflicting_channels_do_not_guess_focus_direction(self):
        a = self.frames(scores=(1, 2, 4))
        b = self.frames(scores=(4, 2, 1))
        frames = [frame for pair in zip(a, b) for frame in pair]
        result = quality.assess_stack(frames, 2, 1000, 0, 2, {})
        self.assertEqual(result["action"], "none")
        self.assertFalse(result["accepted"])

    def test_short_and_flat_stacks_are_uncertain(self):
        for scores in ([1], [1, 2], [1, 1, 1], [0, 0, 0], [1, float('nan'), 1]):
            self.assertEqual(quality.focus_coverage(scores), "uncertain")

    def test_measured_z_direction_overrides_commanded_step(self):
        frames = self.frames(scores=(1, 2, 4))
        for frame, z in zip(frames, (10, 8, 6)):
            frame['z_um'] = z
        self.assertEqual(self.assess(frames, step=2)['shift'], -2)

    def test_stationary_stage_does_not_trigger_focus_motion(self):
        frames = self.frames(scores=(1, 2, 4))
        for frame in frames:
            frame['z_um'] = 10
        result = self.assess(frames)
        self.assertEqual(result['action'], 'none')
        self.assertEqual(result['focus'], ['uncertain'])


if __name__ == "__main__":
    unittest.main()
