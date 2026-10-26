import unittest
from unittest.mock import patch

import numpy as np
import imkit as imk

from modules.utils.image_utils import build_block_mask_data
from modules.utils.textblock import TextBlock


class FreeTextOutlineMaskTests(unittest.TestCase):
    def test_covers_outline_connected_to_bright_background(self):
        image = np.full((100, 100, 3), [160, 130, 100], dtype=np.uint8)
        image[0:73, 37:58] = 255
        image[35:65, 45:50] = 0
        original = image.copy()
        block = TextBlock(text_bbox=[20, 10, 80, 90], text_class="text_free", text="x")
        for clip in (False, True):
            mask, (x, y, _, _) = build_block_mask_data(image, block, clip_to_bubble=clip)
            self.assertEqual(mask[50-y, 37-x], 255)
            self.assertEqual(mask[50-y, 57-x], 255)
            self.assertEqual(mask[50-y, 30-x], 0)
        np.testing.assert_array_equal(image, original)

    def test_unclipped_bubble_keeps_existing_margin(self):
        image = np.full((100, 100, 3), 220, dtype=np.uint8)
        block = TextBlock(text_bbox=[20, 10, 80, 90], bubble_bbox=[10, 0, 90, 100],
                          text_class="text_bubble", text="x")
        def content(crop):
            mask = np.zeros(crop.shape[:2], np.uint8)
            mask[30:40, 30:35] = 255
            return mask
        with patch("modules.detection.utils.content.detect_content_mask_in_bbox", side_effect=content):
            mask, bounds = build_block_mask_data(image, block, clip_to_bubble=False)
        x1, y1, x2, y2 = bounds
        source = content(image[y1:y2, x1:x2])
        source = imk.morphology_ex(source, imk.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        expected = imk.dilate(source, np.ones((5, 5), np.uint8), iterations=3)
        np.testing.assert_array_equal(mask, expected)


if __name__ == "__main__":
    unittest.main()
