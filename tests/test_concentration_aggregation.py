import unittest

import numpy as np

from services.phase_diagram_analyzer import PhaseDiagramAnalyzer


def site(sample, concentration, values, number=0):
    return dict(sample_id=sample, site_number=number, ns_concentration_uM=concentration,
                per_crop_measurements=[dict(dense_phase_fraction=v,
                                            droplet_to_condensate_volume_ratio=1/v) for v in values])


class ConcentrationAggregationTests(unittest.TestCase):
    def test_pools_readings_instead_of_averaging_sample_means(self):
        rows = [site(1, 50, [.1]*2), site(2, 50, [.3]*5), site(3, 50, [.5]*3)]
        result = PhaseDiagramAnalyzer._aggregate_by_concentration(rows)
        self.assertEqual(len(result), 1)
        pooled = result[0]
        self.assertEqual(pooled['site_count'], 3)
        self.assertEqual(pooled['reading_count'], 10)
        self.assertEqual(pooled['sample_ids'], [1, 2, 3])
        self.assertAlmostEqual(pooled['mean_dense_phase_fraction'], .32)
        self.assertAlmostEqual(pooled['std_dense_phase_fraction'], np.std([.1]*2+[.3]*5+[.5]*3))

    def test_keeps_distinct_concentrations_separate(self):
        result = PhaseDiagramAnalyzer._aggregate_by_concentration([
            site(1, 62.5, [.2]), site(2, 62.5, [.3]), site(3, 67.5, [.4]),
        ])
        self.assertEqual([r['ns_concentration_uM'] for r in result], [62.5, 67.5])
        self.assertEqual([r['reading_count'] for r in result], [2, 1])

    def test_multiple_sites_in_same_sample_are_counted(self):
        result = PhaseDiagramAnalyzer._aggregate_by_concentration([
            site(1, 50, [.1], 0), site(1, 50, [.2], 1), site(2, 50, [.3], 0),
        ])[0]
        self.assertEqual(result['site_count'], 3)
        self.assertEqual(result['sample_count'], 2)

    def test_one_concentration_does_not_produce_a_line_fit(self):
        result = PhaseDiagramAnalyzer._aggregate_by_concentration([
            site(1, 50, [.1]), site(2, 50, [.2]), site(3, 50, [.3]),
        ])
        self.assertFalse(PhaseDiagramAnalyzer._fit_dense_fraction_line(result)['success'])
