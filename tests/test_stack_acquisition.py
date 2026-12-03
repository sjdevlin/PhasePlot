"""Exercise real conversion and the retry orchestration without microscope hardware."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np
from PIL import Image

from services.movie_2_tiff import (
    Movie2Tiff, FrameHeader, CAMERA_MOVIE_MAGIC, CAMERA_HEADER_LEN,
    CAMERA_PIXELFORMAT_MONO_16,
)
from services.database_service import DatabaseService
from models.results import StackQualityAttempt
from operators.result_run_operator import ResultRunOperator
from hardware.camera_controller import FlirCameraAdapter


class StackAcquisitionTests(unittest.TestCase):
    def write_movie(self, path, image):
        header = FrameHeader._STRUCT.pack(
            CAMERA_MOVIE_MAGIC, 2, 0, CAMERA_PIXELFORMAT_MONO_16,
            CAMERA_HEADER_LEN, image.nbytes, 0, 0, 0,
            image.shape[1], image.shape[0], image.shape[1] * 2,
        )
        path.write_bytes(header + image.astype('<u2').tobytes())

    def test_inspection_does_not_save_and_saturation_precedes_downsampling(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            movie = root / 'stack.movie'
            image = np.full((8, 8), 1000, dtype=np.uint16)
            image[0, 0] = 65535
            self.write_movie(movie, image)
            converter = Movie2Tiff(output_format='png', downsample=True, convert_8bit=True)
            files, scores = converter.convert(movie, root / 'frame', save_images=False)
            self.assertFalse(files[0].exists())
            self.assertEqual(converter.frame_metrics[0]['maximum_intensity'], 65535)
            self.assertEqual(converter.frame_metrics[0]['saturated_fraction'], 1 / 64)
            saved, saved_scores = converter.convert(movie, root / 'frame')
            self.assertEqual(saved_scores, scores)
            with Image.open(saved[0]) as png:
                self.assertEqual(png.size, (4, 4))
                self.assertEqual(np.asarray(png).dtype, np.uint8)

    def operator(self, metrics, retries=4):
        operator = object.__new__(ResultRunOperator)
        operator.app_config = dict(stack_quality_max_retries=retries,
                                   maxmimum_exposure_time=2000, minimum_exposure_time=100)
        operator.active_channels = [dict(number=2)]
        operator.stack_size = 3
        operator.stack_step_size = 2
        operator._stack_base_z = 100
        operator._stack_capture_frames = [dict(z_um=z) for z in (102, 104, 106)]
        operator._well_quality_settings = {1: dict(exposure=1000, gain=0)}
        operator._site_quality_offsets = {}
        operator.result_run = SimpleNamespace(id=3)
        operator.db = Mock()
        operator.logger = Mock()
        operator.focus_controller = Mock()
        operator.camera_controller = Mock()
        operator._raise_if_stopped = Mock()
        operator._wait_if_paused = Mock()
        operator._take_stack = Mock()
        operator.converter = Mock()
        iterator = iter(metrics)

        def inspect(**kwargs):
            self.assertFalse(kwargs['save_images'])
            operator.converter.frame_metrics = next(iterator)
            return [Path(f'frame_{i}.png') for i in range(len(operator.converter.frame_metrics))], []

        operator.converter.convert.side_effect = inspect
        return operator

    def frames(self, peak=.8, scores=(1, 4, 1), saturation=0):
        return [dict(maximum_intensity=peak * 65535, intensity_limit=65535,
                     focus_score=score, saturated_fraction=saturation) for score in scores]

    def check(self, operator):
        return operator._check_stack_quality('stack.movie', 'frame', SimpleNamespace(id=1), 0)

    def test_retry_restores_original_start_and_remembers_new_exposure(self):
        operator = self.operator([self.frames(.4), self.frames(.8)])
        self.assertEqual(self.check(operator), 'stack_quality_1.movie')
        operator.focus_controller.move_z.assert_called_once_with(100, speed='normal')
        operator._take_stack.assert_called_once()
        self.assertEqual(operator._well_quality_settings[1]['exposure'], 1875)
        records = [json.loads(call.args[0].details_json)
                   for call in operator.db.add_stack_quality_attempt.call_args_list]
        self.assertFalse(records[0]['final_attempt'])
        self.assertTrue(records[1]['decision']['accepted'])
        self.assertEqual(records[0]['settings']['exposure'], 1000)
        self.assertEqual(records[1]['settings']['exposure'], 1875)

    def test_retry_limit_saves_flag_and_does_not_apply_untested_settings(self):
        operator = self.operator([self.frames(.1), self.frames(.1)], retries=1)
        self.check(operator)
        operator._take_stack.assert_called_once()
        self.assertEqual(operator._well_quality_settings[1], dict(exposure=2000, gain=0))
        record = json.loads(operator.db.add_stack_quality_attempt.call_args.args[0].details_json)
        self.assertTrue(record['final_attempt'])
        self.assertFalse(record['decision']['accepted'])
        self.assertEqual(record['next_settings']['gain'], 0)

    def test_focus_correction_is_bounded(self):
        operator = self.operator([self.frames(scores=(1, 2, 4))])
        operator.app_config['stack_focus_max_correction_um'] = 1
        self.check(operator)
        operator._take_stack.assert_not_called()
        record = json.loads(operator.db.add_stack_quality_attempt.call_args.args[0].details_json)
        self.assertEqual(record['decision']['reason'], 'focus_correction_limit')

    def test_capture_applies_well_specific_settings_and_site_offset(self):
        operator = self.operator([])
        operator._load_quality_settings = Mock()
        operator._well_quality_settings[1] = dict(exposure=1800, gain=6)
        operator._site_quality_offsets[(1, 0)] = -2
        operator._take_stack = ResultRunOperator._take_stack.__get__(operator)
        operator.use_autofocus = True
        operator.first_image_offset = -4
        operator.focus_controller.get_z.side_effect = [100, 100, 96, 94, 96, 96, 98, 98, 100]
        operator.illumination_controller = Mock()
        operator.active_channels = [dict(number=2, bitmask='0x04')]
        operator._read_sample_runtime = Mock(return_value=(25, 12))
        sample = SimpleNamespace(id=1, well_row='A', well_column=1)
        operator._take_stack(sample, 0)
        operator.camera_controller.set_exposure_time.assert_called_once_with(1800)
        operator.camera_controller.set_gain.assert_called_once_with(6)
        self.assertEqual(operator.focus_controller.move_z.call_args_list[0].args[0], 96)
        self.assertEqual(operator.focus_controller.move_z.call_args_list[1].args[0], 94)
        self.assertEqual(len(operator._stack_capture_frames), 3)
        self.assertEqual(operator._stack_capture_frames[0]['gain_db'], 6)
        operator.camera_controller.stop_recording.assert_called_once()

    def test_gain_command_disables_automatic_gain_and_validates_range(self):
        camera = object.__new__(FlirCameraAdapter)
        camera.camera_name = 'test_camera'
        camera.temika_comms = Mock()
        camera.set_gain(12.5)
        command = camera.temika_comms.send_command.call_args.args[0]
        self.assertIn('<enumeration feature="GainAuto">Off</enumeration>', command)
        self.assertIn('<float feature="Gain">12.5</float>', command)
        for gain in (-1, 30, float('nan')):
            with self.assertRaises(ValueError):
                camera.set_gain(gain)

    def test_extra_frame_is_removed_before_quality_decision(self):
        operator = self.operator([self.frames(1, saturation=1)[:1] + self.frames()])
        self.check(operator)
        operator._take_stack.assert_not_called()
        record = json.loads(operator.db.add_stack_quality_attempt.call_args.args[0].details_json)
        self.assertEqual(len(record['frames']), 3)
        self.assertTrue(record['decision']['accepted'])

    def test_database_audit_roundtrip_and_run_settings_reload(self):
        db = DatabaseService('sqlite:///:memory:')
        details = dict(next_settings=dict(exposure=1800, gain=3), next_offset_um=-2)
        from datetime import datetime
        db.add_stack_quality_attempt(StackQualityAttempt(
            result_run_id=3, sample_id=1, site_number=0,
            timestamp=datetime.now(), details_json=json.dumps(details)))
        operator = self.operator([])
        operator.db = db
        operator._well_quality_settings = {}
        operator._load_quality_settings(SimpleNamespace(id=1))
        self.assertEqual(operator._well_quality_settings[1], details['next_settings'])
        self.assertEqual(operator._site_quality_offsets[(1, 0)], -2)


if __name__ == '__main__':
    unittest.main()
