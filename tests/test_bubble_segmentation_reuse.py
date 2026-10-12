import unittest
from unittest.mock import patch
import numpy as np
from modules.utils.image_utils import PreparedBlockMasks, build_bubble_clip_mask, generate_mask
from modules.utils.bubble_segmentation import BubbleSegmentation, segment_bubble
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler


class BubbleSegmentationReuseTests(unittest.TestCase):
    def setUp(self):
        self.image = np.full((64,64,3),255,np.uint8)
        self.image[8:56,8:56] = 0
        self.image[10:54,10:54] = 245
        self.image[27:31,24:40] = 0
        self.block = TextBlock(text_bbox=[20,20,44,44],bubble_bbox=[8,8,56,56],text_class='text_bubble',text='x')
        self.cache = PreparedBlockMasks(self.image)

    def test_generation_and_cleanup_share_one_segmentation(self):
        handler = InpaintingHandler.__new__(InpaintingHandler)
        with patch('modules.utils.image_utils.segment_bubble',wraps=segment_bubble) as prepare:
            generate_mask(self.image,[self.block],prepared_masks=self.cache)
            self.assertEqual(prepare.call_count,1)
            handler._get_fast_fill_bubble_masks(self.image,self.block,(0,0,64,64),self.cache)
            self.assertEqual(prepare.call_count,1)

    def test_different_insets_and_bounds_keep_uncached_results(self):
        prepared=self.cache.bubble_segmentation(self.image,self.block)
        self.assertIsNotNone(prepared.mask)
        original=prepared.mask.copy()
        self.assertFalse(prepared.mask.flags.writeable)
        for bounds in ((0,0,64,64),(3,5,59,61),(8,8,56,56)):
            x1,y1,x2,y2=bounds
            for inset in (0,1,2,5,7):
                args=dict(inset=inset,image=self.image,seed_bbox=self.block.xyxy)
                expected=build_bubble_clip_mask((y2-y1,x2-x1),bounds,self.block.bubble_xyxy,**args)
                actual=build_bubble_clip_mask((y2-y1,x2-x1),bounds,self.block.bubble_xyxy,segmentation=prepared,**args)
                np.testing.assert_array_equal(actual,expected)
        np.testing.assert_array_equal(prepared.mask,original)

    def test_image_geometry_and_block_identity_guard_reuse(self):
        with patch('modules.utils.image_utils.segment_bubble',wraps=segment_bubble) as prepare:
            first=self.cache.bubble_segmentation(self.image,self.block)
            self.assertIs(self.cache.bubble_segmentation(self.image,self.block),first)
            self.cache.bubble_segmentation(self.image.copy(),self.block)
            self.block.xyxy[0]+=1
            self.cache.bubble_segmentation(self.image,self.block)
            self.cache.bubble_segmentation(self.image,self.block.deep_copy())
            self.assertEqual(prepare.call_count,4)

    def test_ellipse_fallback_is_reused_without_segmentation(self):
        image=np.full((64,64,3),255,np.uint8)
        cache=PreparedBlockMasks(image)
        with patch('modules.utils.image_utils.segment_bubble',wraps=segment_bubble) as prepare:
            first=cache.bubble_segmentation(image,self.block)
            self.assertIsNone(first.mask)
            self.assertIs(cache.bubble_segmentation(image,self.block),first)
            self.assertEqual(prepare.call_count,1)

    def test_retained_mask_budget_does_not_cache_oversized_results(self):
        result=BubbleSegmentation(np.empty(17*1024*1024,bool))
        with patch('modules.utils.image_utils.segment_bubble',return_value=result):
            self.assertIs(self.cache.bubble_segmentation(self.image,self.block),result)
        self.assertEqual(self.cache.bubble_segments,{})
        self.assertEqual(self.cache.bubble_segment_bytes,0)


if __name__=='__main__':
    unittest.main()
