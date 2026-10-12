import unittest
from unittest.mock import patch
from types import SimpleNamespace
import numpy as np
import mahotas as mh
import imkit as imk
from imkit.components import label_binary, labels_in
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler


class MaskNumpyOptimizationTests(unittest.TestCase):
    def test_labeling_keeps_ownership_connectivity_and_input(self):
        image = np.eye(8, dtype=bool)
        original = image.copy()
        for connectivity in (4, 8):
            structure = np.ones((3, 3), bool) if connectivity == 8 else np.array([[0,1,0],[1,1,1],[0,1,0]], bool)
            expected, count = mh.label(image, Bc=structure)
            first, actual_count = label_binary(image, connectivity, structure)
            first[:] = 77
            second, second_count = label_binary(image, connectivity, structure)
            np.testing.assert_array_equal(second, expected)
            np.testing.assert_array_equal(image, original)
            self.assertEqual((actual_count, second_count), (count, count))
            byte_labels, _ = label_binary(image.astype(np.uint8)*255, connectivity, structure)
            np.testing.assert_array_equal(byte_labels, expected)

    def test_uniformity_intermediate_reuse_preserves_verdicts(self):
        handler = InpaintingHandler.__new__(InpaintingHandler)
        image = np.full((30,30,3),255,np.uint8)
        bubble = np.ones((30,30),bool)
        block = TextBlock(text_bbox=[10,10,20,20],bubble_bbox=[0,0,30,30],text_class='text_bubble',text='x')
        masks = [np.zeros((30,30),np.uint8),np.zeros((30,30),np.uint8)]
        masks[0][12:15,12:15]=255; masks[1][10:16,10:16]=255
        expected = [handler._is_fast_fill_bubble_background_uniform(image,block,(0,0,30,30),mask,bubble) for mask in masks]
        with patch('pipeline.inpainting.imk.erode',wraps=imk.erode) as erode:
            prepared = handler._prepare_uniformity(bubble)
            saved = prepared[0].copy()
            actual = [handler._is_fast_fill_bubble_background_uniform(image,block,(0,0,30,30),mask,bubble,prepared) for mask in masks]
            self.assertEqual(erode.call_count,1)
        self.assertEqual(actual,expected)
        np.testing.assert_array_equal(prepared[0],saved)

    def test_lookup_matches_isin_for_component_labels(self):
        rng = np.random.default_rng(643)
        for count in (1,2,17,255):
            labels = rng.integers(0,count,(19,27),dtype=np.int32)[:,::2]
            for selected in ([],[0],[count-1],[-1,count+1],list(range(0,count,2)),[1.5]):
                np.testing.assert_array_equal(labels_in(labels,selected,count),np.isin(labels,selected))

    def test_cropped_summary_keeps_full_image_coordinates_and_order(self):
        rng = np.random.default_rng(125)
        handler=InpaintingHandler.__new__(InpaintingHandler)
        for _ in range(30):
            mask=np.zeros((45,61),np.uint8)
            mask[11:30,19:42]=(rng.random((19,23))<.2).astype(np.uint8)*255
            count,_labels,stats,_=imk.connected_components_with_stats(mask,8,compute_centroids=False)
            areas=stats[1:,imk.CC_STAT_AREA]
            if count<=1:
                expected=(0,0,None)
            else:
                label=int(np.argmax(areas))+1
                expected=(count-1,int(stats[label,imk.CC_STAT_AREA]),tuple(map(int,stats[label,:4])))
            self.assertEqual(handler._residual_component_summary(mask),expected)
        self.assertEqual(handler._residual_component_summary(np.zeros((4,4),np.uint8)),(0,0,None))

    def test_cropped_contours_keep_boxes_for_holes_and_page_edges(self):
        handler=InpaintingHandler.__new__(InpaintingHandler)
        handler.main_page=None
        handler.inpainter_cache=SimpleNamespace(force_full_image_inpainting=False)
        image=np.full((64,80,3),255,np.uint8)
        for corner in (False,True):
            mask=np.zeros((64,80),np.uint8)
            mask[19:36,27:49]=255;mask[23:31,33:44]=0
            if corner:mask[0,0]=255;mask[-1,-1]=255
            expected=[imk.bounding_rect(c) for c in imk.find_contours(mask)[0]]
            with (
                patch.object(handler,'_apply_fast_bubble_cleanup',return_value=(image.copy(),mask.copy(),0)),
                patch('pipeline.inpainting.merge_overlapping_padded_boxes',side_effect=lambda boxes,*a: self._verify_boxes(boxes,expected)),
                patch.object(handler,'_inpaint_by_patches',return_value=image.copy()),
                patch.object(handler,'_inpaint_full_image',return_value=image.copy()),
            ):
                handler.inpaint_image(image,mask,SimpleNamespace(hd_strategy='Resize',hd_strategy_resize_limit=960),[])

    def _verify_boxes(self,boxes,expected):
        self.assertEqual(boxes,expected)
        return [(x,y,x+w,y+h) for x,y,w,h in boxes]

    def test_inplace_blending_matches_original_expression(self):
        rng=np.random.default_rng(483)
        for _ in range(30):
            crop=rng.integers(0,256,(17,23,3),np.uint8)
            region=rng.random((17,23))>.4
            bubble=rng.random((17,23))>.1
            color=rng.uniform(0,255,3).astype(np.float32)
            soft=imk.gaussian_blur(region.astype(np.uint8)*255,1.0).astype(np.float32)/255.0
            soft=np.clip(soft,0,1)[...,None]*bubble[...,None]
            expected=np.clip(np.round(crop.astype(np.float32)*(1-soft)+color.reshape(1,1,3)*soft),0,255).astype(np.uint8)
            handler=InpaintingHandler.__new__(InpaintingHandler)
            block=TextBlock(text_bbox=[0,0,23,17],text_class='text_free',text='x')
            actual=crop.copy();residual=region.astype(np.uint8)*255
            with (
                patch.object(handler,'_get_fast_fill_regions',return_value=(region,~region)),
                patch.object(handler,'_estimate_fast_fill_color',return_value=(color,'ok')),
                patch.object(handler,'_get_associated_residual_components',return_value=region),
            ):
                handler._fast_fill_block(actual,residual,block,(0,0,23,17),region.astype(np.uint8)*255,bubble_mask=bubble)
            # text_free intentionally discards the bubble mask.
            soft=imk.gaussian_blur(region.astype(np.uint8)*255,1.0).astype(np.float32)/255.0
            soft=np.clip(soft,0,1)[...,None]
            expected=np.clip(np.round(crop.astype(np.float32)*(1-soft)+color.reshape(1,1,3)*soft),0,255).astype(np.uint8)
            np.testing.assert_array_equal(actual,expected)


if __name__=='__main__':unittest.main()
