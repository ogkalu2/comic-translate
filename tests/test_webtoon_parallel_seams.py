import threading
import unittest
from types import SimpleNamespace

import numpy as np

from modules.inpainting.schema import Config
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler
from pipeline.parallel_inpainting import ParallelInpainting
from pipeline.webtoon_batch.chunk import ChunkMixin


class TestParallelSeamCleanup(unittest.TestCase):
    def fixture(self):
        mixin = ChunkMixin()
        mixin.seam_crop_pad_x = mixin.seam_crop_pad_y = 48
        owner_thread = threading.get_ident()

        def scene_offset(index):
            self.assertEqual(threading.get_ident(), owner_thread, 'cleanup worker read canvas')
            return index * 100

        mixin._get_page_scene_offset = scene_offset
        top = np.full((100, 80, 3), 255, dtype=np.uint8)
        bottom = top.copy()
        for x in [14, 24, 34]:
            top[85:100, x:x + 5] = 0
            bottom[0:15, x:x + 5] = 0
        records = [
            dict(image=top, path='top.png', global_index=0, y_offset=0),
            dict(image=bottom, path='bottom.png', global_index=1, y_offset=0),
        ]
        block = TextBlock(text_bbox=np.array([10, 80, 50, 120]), text='source', translation='Translated')
        handler = InpaintingHandler(None)

        def model(image, mask, config):
            cleaned = image.copy()
            cleaned[mask > 0] = 255
            return cleaned

        handler.inpainter_cache = model
        handler.cached_inpainter_key = 'fake'
        job = SimpleNamespace(top_page_index=0, bottom_page_index=1, matches=[SimpleNamespace(owner_block=block)])
        return mixin, records, block, handler, job

    def test_background_preparation_matches_sequential_pixels_and_coordinates(self):
        mixin, records, block, handler, seam_job = self.fixture()
        config = Config(hd_strategy='Original')

        def prepare(blocks):
            job = SimpleNamespace(top_page_index=0, bottom_page_index=1,
                                  matches=[SimpleNamespace(owner_block=b) for b in blocks])
            return mixin._prepare_seam_inpaint(job, records, config=config, inpainting_handler=handler)

        expected = prepare([block])
        self.assertIsNotNone(expected)
        preparation = ParallelInpainting([block], prepare)
        with preparation:
            pass
        actual = preparation.finish([block])
        np.testing.assert_array_equal(actual[0], expected[0])
        np.testing.assert_array_equal(actual[1], expected[1])
        self.assertEqual(actual[2], expected[2])
        patches = mixin._extract_prepared_seam_patches(seam_job, records, actual)
        expected_patches = mixin._extract_prepared_seam_patches(seam_job, records, expected)
        for page in [0, 1]:
            self.assertTrue(patches[page])
            self.assertEqual(len(patches[page]), len(expected_patches[page]))
            for patch, baseline in zip(patches[page], expected_patches[page]):
                self.assertEqual(patch['bbox'], baseline['bbox'])
                self.assertEqual(patch['scene_pos'], baseline['scene_pos'])
                np.testing.assert_array_equal(patch['image'], baseline['image'])
                self.assertEqual(patch['file_path'], records[page]['path'])
                self.assertGreaterEqual(patch['bbox'][1], 0)
                self.assertLessEqual(patch['bbox'][1] + patch['bbox'][3], 100)

    def test_omitted_seam_translation_discards_all_prepared_patches(self):
        mixin, records, block, handler, seam_job = self.fixture()
        started, request_done = threading.Event(), threading.Event()

        def prepare(blocks):
            started.set()
            self.assertTrue(request_done.wait(2))
            for b in blocks:
                b.translation = 'pending'
            job = SimpleNamespace(top_page_index=0, bottom_page_index=1,
                                  matches=[SimpleNamespace(owner_block=b) for b in blocks])
            return mixin._prepare_seam_inpaint(job, records,
                config=Config(hd_strategy='Original'), inpainting_handler=handler)

        before = [record['image'].copy() for record in records]
        preparation = ParallelInpainting([block], prepare)
        with preparation:
            self.assertTrue(started.wait(2))
            block.translation = ''
            request_done.set()
        self.assertEqual(mixin._extract_prepared_seam_patches(seam_job, records, preparation.finish([])), {0: [], 1: []})
        for record, original in zip(records, before):
            np.testing.assert_array_equal(record['image'], original)


if __name__ == '__main__':
    unittest.main(verbosity=2)
