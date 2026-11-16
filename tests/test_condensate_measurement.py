import unittest
from unittest.mock import patch
from types import SimpleNamespace

import cv2
import numpy as np

from services.phase_diagram_analyzer import PhaseDiagramAnalyzer


class CondensateMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.analyzer = object.__new__(PhaseDiagramAnalyzer)
        self.analyzer.condensate_min_circularity = .85
        self.analyzer.condensate_boundary_mode = 'radial_falloff'
        self.analyzer.condensate_min_radial_support = .75
        self.analyzer.condensate_radial_support_tolerance = .08
        self.analyzer.condensate_min_axis_ratio = .90
        self.analyzer.condensate_max_diameter_fraction = .90
        self.droplet = SimpleNamespace(center_x=100., center_y=100., radius_px=85., diameter_px=170.)

    def image(self):
        image = np.full((200, 200), 30, np.float32)
        cv2.circle(image, (100, 100), 85, 100, -1)
        return image

    def measure(self, image):
        return self.analyzer._measure_condensate(crop_gray=image, droplet=self.droplet)

    def test_measures_core_instead_of_whole_droplet(self):
        image = self.image()
        cv2.circle(image, (100, 100), 25, 240, -1)
        measurement, reason = self.measure(image)
        self.assertIsNone(reason)
        self.assertAlmostEqual(measurement['diameter_px'], 50, delta=2)

    def test_intensity_contour_mode_does_not_apply_radial_filter(self):
        self.analyzer.condensate_boundary_mode = 'intensity_contour'
        image = self.image()
        cv2.circle(image, (100, 100), 25, 240, -1)
        with patch.object(self.analyzer, '_refine_condensate_edge',
                          side_effect=AssertionError('Unexpected radial refinement')):
            measurement, reason = self.measure(image)
        self.assertIsNone(reason)
        self.assertAlmostEqual(measurement['diameter_px'], 50, delta=2)

    def test_accepts_core_near_ninety_percent_of_droplet(self):
        image = self.image()
        cv2.circle(image, (100, 100), 76, 240, -1)
        measurement, reason = self.measure(image)
        self.assertIsNone(reason)
        self.assertAlmostEqual(measurement['diameter_px'], 152, delta=3)

    def test_accepts_displaced_circular_core(self):
        image = self.image()
        cv2.circle(image, (120, 105), 20, 240, -1)
        measurement, reason = self.measure(image)
        self.assertIsNone(reason)
        self.assertAlmostEqual(measurement['center_x'], 120, delta=1)
        self.assertAlmostEqual(measurement['diameter_px'], 40, delta=2)

    def test_rejects_dilute_droplet_without_core(self):
        measurement, reason = self.measure(self.image())
        self.assertIsNone(measurement)
        self.assertIn('no_distinct_bright_condensate', reason)

    def test_rejects_irregular_or_hollow_regions(self):
        for shape in ('ellipse', 'lobed', 'ring', 'whole'):
            with self.subTest(shape=shape):
                image = self.image()
                if shape == 'ellipse':
                    cv2.ellipse(image, (100, 100), (30, 16), 0, 0, 360, 240, -1)
                elif shape == 'lobed':
                    cv2.circle(image, (86, 100), 22, 240, -1)
                    cv2.circle(image, (114, 100), 22, 240, -1)
                elif shape == 'ring':
                    cv2.circle(image, (100, 100), 28, 240, -1)
                    cv2.circle(image, (100, 100), 15, 100, -1)
                else:
                    cv2.circle(image, (100, 100), 79, 240, -1)
                measurement, reason = self.measure(image)
                self.assertIsNone(measurement)
                self.assertIsNotNone(reason)

    def test_accepts_noisy_core_without_changing_source(self):
        image = self.image()
        cv2.circle(image, (100, 100), 25, 240, -1)
        image += np.random.default_rng(8).normal(0, 3, image.shape).astype(np.float32)
        original = image.copy()
        measurement, reason = self.measure(image)
        self.assertIsNone(reason)
        self.assertAlmostEqual(measurement['diameter_px'], 50, delta=2)
        np.testing.assert_array_equal(image, original)

    def test_rejects_smooth_bright_whole_droplet(self):
        yy, xx = np.indices((200, 200))
        rho = np.hypot(xx-100, yy-100)
        image = (30 + 210 / (1 + np.exp((rho-84)/3))).astype(np.float32)
        measurement, reason = self.measure(image)
        self.assertIsNone(measurement)
        self.assertIsNotNone(reason)

    def test_refines_interior_estimate_to_actual_edge(self):
        image = self.image()
        cv2.circle(image, (100, 100), 30, 240, -1)
        smooth = cv2.GaussianBlur(image, (5, 5), 1)
        refined, reason = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 23., self.droplet, 1.)
        self.assertIsNone(reason)
        self.assertAlmostEqual(refined[2], 30, delta=1)

    def test_rejects_refinement_onto_outer_droplet_boundary(self):
        smooth = cv2.GaussianBlur(self.image(), (5, 5), 1)
        refined, reason = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 65., self.droplet, 1.)
        self.assertIsNone(refined)
        self.assertEqual(reason, 'condensate_boundary_unresolved_at_droplet_edge')

    def test_small_seed_cannot_hide_stronger_outer_boundary(self):
        smooth = cv2.GaussianBlur(self.image(), (5, 5), 1)
        refined, reason = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 15., self.droplet, 1.)
        self.assertIsNone(refined)
        self.assertEqual(reason, 'condensate_boundary_unresolved_at_droplet_edge')

    def test_relaxed_settings_preserve_outer_edge_rejection(self):
        self.analyzer.condensate_min_circularity = .80
        self.analyzer.condensate_min_radial_support = .65
        self.analyzer.condensate_radial_support_tolerance = .10
        smooth = cv2.GaussianBlur(self.image(), (5, 5), 1)
        refined, reason = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 15., self.droplet, 1.)
        self.assertIsNone(refined)
        self.assertEqual(reason, 'condensate_boundary_unresolved_at_droplet_edge')

    def test_radial_support_setting_controls_partial_edge_acceptance(self):
        yy, xx = np.indices((200, 200))
        angle = np.arctan2(yy-100, xx-100)
        image = self.image()
        cv2.circle(image, (100, 100), 30, 240, -1)
        image[(angle > .8) & (angle < 2.5)] = 100
        smooth = cv2.GaussianBlur(image, (5, 5), 1)
        self.analyzer.condensate_min_radial_support = .85
        strict, _ = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 28., self.droplet, 1.)
        self.analyzer.condensate_min_radial_support = .65
        relaxed, reason = self.analyzer._refine_condensate_edge(
            smooth, 100., 100., 28., self.droplet, 1.)
        self.assertIsNone(strict)
        self.assertIsNone(reason)
        self.assertAlmostEqual(relaxed[2], 30, delta=1)


if __name__ == '__main__':
    unittest.main()
