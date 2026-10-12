import unittest
from unittest.mock import patch
import numpy as np
import mahotas as mh
import imkit as imk
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler


class MaskCpuOptimizationTests(unittest.TestCase):
    def test_optional_centroids_preserve_labels_and_statistics(self):
        rng = np.random.default_rng(245)
        for shape in ((1, 1), (1, 17), (19, 1), (17, 23)):
            for connectivity in (4, 8):
                for image in (np.zeros(shape, np.uint8), np.ones(shape, np.uint8),
                              (rng.random(shape) < .35).astype(np.uint8)):
                    expected = imk.connected_components_with_stats(image, connectivity)
                    with patch('imkit.transforms.np.indices', side_effect=AssertionError('coordinate grid allocated')):
                        actual = imk.connected_components_with_stats(image, connectivity, compute_centroids=False)
                    self.assertEqual(actual[0], expected[0])
                    np.testing.assert_array_equal(actual[1], expected[1])
                    np.testing.assert_array_equal(actual[2], expected[2])
                    self.assertIsNone(actual[3])
                    self.assertIsInstance(expected[3], np.ndarray)

    def test_rectangular_morphology_matches_mahotas_at_edges(self):
        rng = np.random.default_rng(842)
        for shape in ((1, 1), (1, 17), (19, 1), (17, 23)):
            for dtype in (np.bool_, np.uint8):
                masks = [np.zeros(shape, dtype), np.ones(shape, dtype),
                         (rng.random(shape) < .4).astype(dtype)]
                if dtype == np.uint8:
                    masks += [rng.integers(0, 256, shape, dtype=np.uint8)]
                for mask in masks:
                    for kernel_shape in ((1, 1), (3, 3), (5, 3), (9, 9)):
                        kernel = np.ones(kernel_shape, bool)
                        for iterations in (1, 2, 3):
                            for fn, native in ((imk.dilate, mh.dilate), (imk.erode, mh.erode)):
                                expected = mask.copy()
                                # Existing byte iterations collapse to a larger window;
                                # a single byte pass retains Mahotas' grayscale offsets.
                                if dtype == np.uint8 and iterations > 1:
                                    height, width = (1 + iterations * (s - 1) for s in kernel.shape)
                                    if width > 1:
                                        expected = native(expected, np.ones((1, width), bool))
                                    if height > 1:
                                        expected = native(expected, np.ones((height, 1), bool))
                                else:
                                    for _ in range(iterations):
                                        expected = native(expected, kernel)
                                np.testing.assert_array_equal(fn(mask, kernel, iterations), (expected > 0).astype(np.uint8) * 255)
                        np.testing.assert_array_equal(imk.morphology_ex(mask, imk.MORPH_OPEN, kernel), mh.open(mask, kernel))
                        np.testing.assert_array_equal(imk.morphology_ex(mask, imk.MORPH_CLOSE, kernel), mh.close(mask, kernel))

    def test_nonrectangular_and_even_kernels_keep_existing_behavior(self):
        rng = np.random.default_rng(486)
        mask = rng.integers(0, 256, (17, 23), dtype=np.uint8)[:, ::2]
        for kernel in (np.ones((2, 4), bool), np.eye(3, dtype=bool)):
            np.testing.assert_array_equal(imk.morphology_ex(mask, imk.MORPH_CLOSE, kernel), mh.close(mask, kernel))
            np.testing.assert_array_equal(imk.dilate(mask, kernel), (mh.dilate(mask, kernel) > 0).astype(np.uint8) * 255)

    def test_binary_byte_dilation_matches_boolean_separable_path(self):
        rng = np.random.default_rng(728)
        for shape in ((1,1),(1,19),(19,1),(13,23),(83,91)):
            for mask in (np.zeros(shape,bool),np.ones(shape,bool),rng.random(shape)<.3):
                for size in (3,5,9,17):
                    for iterations in (1,2,3):
                        kernel=np.ones((size,size),np.uint8)
                        expected=imk.dilate(mask.astype(np.uint8),kernel,iterations)>0
                        actual=imk.dilate(mask,kernel,iterations)>0
                        np.testing.assert_array_equal(actual,expected)

    def test_other_morphology_operations_keep_values_and_errors(self):
        kernel = np.ones((3, 3), bool)
        for dtype in (np.bool_, np.uint8):
            image = np.eye(7, dtype=dtype)
            for op, reference in (
                (imk.MORPH_GRADIENT, lambda: mh.dilate(image, kernel) - mh.erode(image, kernel)),
                (imk.MORPH_TOPHAT, lambda: image - mh.open(image, kernel)),
                (imk.MORPH_BLACKHAT, lambda: mh.close(image, kernel) - image),
            ):
                try:
                    expected = reference()
                except TypeError:
                    with self.assertRaises(TypeError):
                        imk.morphology_ex(image, op, kernel)
                else:
                    np.testing.assert_array_equal(imk.morphology_ex(image, op, kernel), expected)

    def _check_uniformity(self, different):
        image = np.full((20, 20, 3), 255, np.uint8)
        mask = np.zeros((20, 20), np.uint8)
        mask[8:12, 8:12] = 255
        reference = mask.copy()
        if different:
            reference[6, 6] = 255
        block = TextBlock(text_bbox=[8, 8, 12, 12], bubble_bbox=[0, 0, 20, 20], text_class='text_bubble', text='x')
        handler = InpaintingHandler.__new__(InpaintingHandler)
        bubble = np.ones((20, 20), bool)
        with (
            patch.object(handler, '_get_fast_fill_bounds', return_value=(0, 0, 20, 20)),
            patch.object(handler, '_get_fast_fill_bubble_masks', return_value=(bubble, bubble)),
            patch.object(handler, '_get_fast_fill_uniformity_mask', return_value=reference),
            patch.object(handler, '_is_fast_fill_bubble_background_uniform', side_effect=[(True, 'ok'), (False, 'artwork')]) as check,
            patch.object(handler, '_fast_fill_block', return_value=(True, 'ok')),
            patch('pipeline.inpainting.clip_mask_components_to_bubble', side_effect=lambda mask, *a, **kw: mask),
        ):
            _cleaned, _residual, count = handler._apply_fast_bubble_cleanup(image, mask, [block])
        self.assertEqual(check.call_count, 2 if different else 1)
        self.assertEqual(count, 0 if different else 1)

    def test_identical_uniformity_mask_reuses_the_first_verdict(self):
        self._check_uniformity(False)

    def test_different_uniformity_mask_still_checks_and_rejects_artwork(self):
        self._check_uniformity(True)


if __name__ == '__main__':
    unittest.main()
