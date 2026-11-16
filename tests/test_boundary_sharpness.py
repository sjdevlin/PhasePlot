import unittest

import cv2
import numpy as np

from services.phase_diagram_analyzer import PhaseDiagramAnalyzer


class BoundarySharpnessTests(unittest.TestCase):
    circle = dict(center_x=64., center_y=64., radius_px=30.)

    def image(self, sigma):
        image = np.full((128, 128), 100., np.float32)
        cv2.circle(image, (64, 64), 30, 300., -1)
        return cv2.GaussianBlur(image, (0, 0), sigma)

    def score(self, image):
        return PhaseDiagramAnalyzer._boundary_sharpness(image, self.circle)

    def test_prefers_sharp_boundary_to_blurred_boundary(self):
        self.assertGreater(self.score(self.image(.6)), self.score(self.image(4.)))

    def test_edge_cutoff_is_strict_and_rejects_nonfinite_values(self):
        analyzer = object.__new__(PhaseDiagramAnalyzer)
        analyzer.min_edge_sharpness = .125
        for value in (0., .1249, .125, float('nan'), float('inf')):
            self.assertFalse(analyzer._passes_edge_threshold(value))
        self.assertTrue(analyzer._passes_edge_threshold(.1251))

    def test_exposure_scaling_does_not_change_focus_ranking(self):
        sharp = self.image(.6)
        blurred = self.image(4.)
        self.assertAlmostEqual(self.score(sharp), self.score(sharp * 8 + 2000), places=5)
        self.assertGreater(self.score(sharp), self.score(blurred * 8 + 2000))

    def test_ignores_sharp_texture_far_from_boundary(self):
        blurred = self.image(4.)
        textured = blurred.copy()
        textured[58:70, 58:70:2] = 2000
        self.assertAlmostEqual(self.score(blurred), self.score(textured), places=5)

    def test_weak_contrast_does_not_inflate_ranking_gradient(self):
        weak = 100 + (self.image(.6)-100)*.05
        strong = self.image(2.)
        weak_metrics = PhaseDiagramAnalyzer._boundary_metrics(weak, self.circle)
        strong_metrics = PhaseDiagramAnalyzer._boundary_metrics(strong, self.circle)
        self.assertGreater(weak_metrics['edge_sharpness'], strong_metrics['edge_sharpness'])
        self.assertGreater(strong_metrics['boundary_gradient'], weak_metrics['boundary_gradient'])

    def test_context_restores_boundary_samples_outside_tight_crop(self):
        image = self.image(.6)
        box = (32, 32, 96, 96)
        local = dict(self.circle, center_x=32., center_y=32.)
        self.assertEqual(self.score(image), PhaseDiagramAnalyzer._boundary_in_context(
            image, box, local)['edge_sharpness'])
        self.assertEqual(PhaseDiagramAnalyzer._boundary_sharpness(image[32:96, 32:96], local), 0)


if __name__ == '__main__':
    unittest.main()
