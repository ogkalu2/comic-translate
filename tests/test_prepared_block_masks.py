import unittest
from unittest.mock import patch
from types import SimpleNamespace
import numpy as np
from modules.utils.image_utils import PreparedBlockMasks, generate_mask
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler, call_inpaint_image

class PreparedBlockMaskTests(unittest.TestCase):
    def setUp(self):
        self.image = np.full((40,40,3),255,np.uint8)
        self.block = TextBlock(text_bbox=[10,10,20,20],bubble_bbox=[2,2,38,38],text_class='text_bubble',text='x')
        self.cache = PreparedBlockMasks(self.image)
        self.mask = np.ones((12,12),np.uint8)*255
        self.bounds = (4,4,16,16)

    def test_generated_masks_are_reused_without_segmentation(self):
        with patch('modules.utils.image_utils.build_block_mask_data',return_value=(self.mask,self.bounds)) as build:
            generate_mask(self.image,[self.block],prepared_masks=self.cache)
            self.assertEqual(build.call_count,1)
        handler = InpaintingHandler.__new__(InpaintingHandler)
        with patch('pipeline.inpainting.build_block_mask_data',side_effect=AssertionError('rebuilt')):
            mask,bounds=handler._get_prepared_block_mask(self.image,self.block,self.cache)
        np.testing.assert_array_equal(mask,self.mask)
        self.assertEqual(bounds,self.bounds)
        mask[:]=0
        np.testing.assert_array_equal(self.cache.get(self.image,self.block)[0],self.mask)

    def test_other_images_geometry_padding_and_blocks_cannot_reuse(self):
        self.cache.store(self.image,self.block,5,self.mask,self.bounds)
        self.assertIsNone(self.cache.get(self.image.copy(),self.block))
        self.assertIsNone(self.cache.get(self.image,self.block,3))
        self.assertIsNone(self.cache.get(self.image,self.block.deep_copy()))
        self.block.xyxy[0]+=1
        self.assertIsNone(self.cache.get(self.image,self.block))

    def test_known_empty_mask_is_reused(self):
        self.cache.store(self.image,self.block,5,None,None)
        handler=InpaintingHandler.__new__(InpaintingHandler)
        with patch('pipeline.inpainting.build_block_mask_data',side_effect=AssertionError('rebuilt')):
            self.assertEqual(handler._get_prepared_block_mask(self.image,self.block,self.cache),(None,None))

    def test_text_filter_skips_do_not_poison_later_routing(self):
        self.block.text='';self.block.translation=''
        generate_mask(self.image,[self.block],prepared_masks=self.cache)
        self.assertIsNone(self.cache.get(self.image,self.block))

    def test_manual_mask_still_builds_its_independent_reference(self):
        handler=InpaintingHandler.__new__(InpaintingHandler)
        with patch('pipeline.inpainting.build_block_mask_data',return_value=(self.mask,self.bounds)) as build:
            handler._get_prepared_block_mask(self.image,self.block,None)
        build.assert_called_once()

    def test_dispatch_preserves_legacy_and_forwards_supported_cache(self):
        legacy=SimpleNamespace(inpaint_image=lambda image,mask,config: image)
        self.assertIs(call_inpaint_image(legacy,self.image,self.mask,None,[self.block],self.cache),self.image)
        seen=[]
        handler=SimpleNamespace(inpaint_image=lambda image,mask,config,blk_list=None,prepared_masks=None:seen.append(prepared_masks))
        call_inpaint_image(handler,self.image,self.mask,None,[self.block],self.cache)
        self.assertEqual(seen,[self.cache])

if __name__=='__main__':unittest.main()
