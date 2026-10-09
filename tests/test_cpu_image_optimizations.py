import unittest
from unittest.mock import Mock, patch

import mahotas as mh
import numpy as np
from PIL import Image
import imkit as imk
from modules.utils.ppocr import detector_input, detector_size, recognition_input, recognition_width
from modules.utils.image_statistics import pixel_quantiles, pixel_median
from modules.detection.comic_ppocr_lines import ComicPpocrLineDetector
from modules.utils.textblock import TextBlock
from pipeline.inpainting import InpaintingHandler


class CpuImageOptimizationTests(unittest.TestCase):
    def test_repeated_morphology_matches_mahotas_at_image_edges(self):
        rng = np.random.default_rng(42)
        for shape in [(1, 1), (2, 3), (25, 37)]:
            for dtype in (np.uint8, np.bool_):
                for kernel in (np.ones((3, 3)), np.ones((3, 5)), np.ones((1, 5)), np.eye(3), np.ones((2, 2))):
                    for iterations in (0, 1, 2, 3, 7):
                        for fill in (0, 1, 2):
                            mask = rng.integers(0, 2, shape, dtype=np.uint8) if fill == 2 else np.full(shape, fill, dtype=np.uint8)
                            mask = mask.astype(dtype)
                            if dtype == np.uint8:
                                mask *= 255
                            for operation, reference in ((imk.dilate, mh.dilate), (imk.erode, mh.erode)):
                                expected = mask.copy()
                                for _ in range(iterations):
                                    expected = reference(expected, kernel > 0)
                                expected = (expected > 0).astype(np.uint8) * 255
                                with self.subTest(shape=shape, dtype=dtype, kernel=kernel.shape, iterations=iterations, fill=fill):
                                    np.testing.assert_array_equal(operation(mask, kernel, iterations), expected)

    def test_detector_and_recognition_preparation_preserve_float_bits(self):
        rng = np.random.default_rng(7)
        for shape in [(9, 21, 3), (300, 470, 3), (25, 2900, 4), (900, 31, 3)]:
            image = rng.integers(0, 256, shape, dtype=np.uint8)[::2, ::2]
            h, w = detector_size(*image.shape[:2])
            bgr = imk.resize(image[:, :, :3][:, :, ::-1], (w, h), mode=Image.Resampling.BILINEAR)
            expected = bgr.astype(np.float32) / 255.0
            expected = (expected - np.array([.485, .456, .406], np.float32)) / np.array([.229, .224, .225], np.float32)
            expected = np.ascontiguousarray(expected.transpose(2, 0, 1)[None])
            np.testing.assert_array_equal(detector_input(image).view(np.uint32), expected.view(np.uint32))
            resized = imk.resize(image[:, :, :3][:, :, ::-1], (recognition_width(image), 48), mode=Image.Resampling.BILINEAR)
            expected = np.ascontiguousarray((resized.astype(np.float32) / 127.5 - 1).transpose(2, 0, 1))
            np.testing.assert_array_equal(recognition_input(image).view(np.uint32), expected.view(np.uint32))

    def test_histogram_quantiles_match_numpy_linear_interpolation(self):
        rng = np.random.default_rng(8)
        for count in (1, 2, 7, 1023, 1024, 4096, 90001):
            for source in (rng.integers(0, 256, (count, 3), np.uint8), np.full((count, 3), 127, np.uint8)):
                pixels = source[:, ::-1]
                np.testing.assert_array_equal(pixel_quantiles(pixels, [10, 20, 50, 80, 90]), np.percentile(pixels.astype(np.float32), [10, 20, 50, 80, 90], axis=0))
                np.testing.assert_array_equal(pixel_median(pixels), np.median(pixels.astype(np.float32), axis=0))
        pixels = rng.normal(size=(2000, 3)).astype(np.float32)
        np.testing.assert_array_equal(pixel_median(pixels), np.median(pixels, axis=0))

    def test_line_batches_preserve_block_order_and_bound_input_memory(self):
        detector = ComicPpocrLineDetector()
        calls = []
        session = Mock()
        session.get_inputs.return_value = [Mock(name="input")]
        session.get_inputs.return_value[0].name = "input"
        session.get_outputs.return_value = [Mock(name="output")]
        session.get_outputs.return_value[0].name = "output"
        def run(_names, feed):
            tensor = feed["input"]
            calls.append(tensor.shape)
            self.assertLessEqual(tensor.nbytes, 32 * 1024 * 1024)
            return [np.zeros((len(tensor), 1, 8, 8), np.float32)]
        session.run.side_effect = run
        detector.session = session
        image = np.full((600, 600, 3), 255, np.uint8)
        blocks = [TextBlock(text_bbox=[100 + x * 100, 100 + y * 100, 140 + x * 100, 140 + y * 100]) for y in range(3) for x in range(3)]
        quad = np.array([[30, 30], [50, 30], [50, 50], [30, 50]])
        with patch("modules.detection.comic_ppocr_lines.detector_quads", return_value=[quad]):
            result = detector.annotate(image, blocks)
        self.assertEqual([id(block) for block in result], [id(block) for block in blocks])
        self.assertEqual([shape[0] for shape in calls], [4, 4, 1])
        self.assertTrue(all(block.lines for block in result))

    def test_failed_line_inference_does_not_mark_legacy_lines_complete(self):
        detector = ComicPpocrLineDetector()
        session = Mock()
        session.get_inputs.return_value = [Mock()]
        session.get_inputs.return_value[0].name = "input"
        session.get_outputs.return_value = [Mock()]
        session.get_outputs.return_value[0].name = "output"
        session.run.side_effect = RuntimeError("inference failed")
        detector.session = session
        block = TextBlock(text_bbox=[100, 100, 140, 140], line_detector="legacy")
        with self.assertRaisesRegex(RuntimeError, "inference failed"):
            detector.annotate(np.full((200, 200, 3), 255, np.uint8), [block])
        self.assertEqual(block.line_detector, "legacy")

    def test_auto_language_extrema_match_the_scalar_recipe(self):
        from modules.detection.script_detection import _black_white, _stats_ile
        rng = np.random.default_rng(23)
        for width in (1, 2, 3, 17, 1024):
            for row in (rng.integers(0, 256, width, dtype=np.uint8), np.full(width, 123, np.uint8)):
                minima = np.zeros(256, np.int64)
                maxima = np.zeros(256, np.int64)
                for i in range(1, len(row) - 1):
                    previous, current, following = map(int, row[i - 1:i + 2])
                    if (current < previous and current <= following) or (current <= previous and current < following):
                        minima[current] += 1
                    if (current > previous and current >= following) or (current >= previous and current > following):
                        maxima[current] += 1
                if not np.any(minima):
                    minima[0] = 1
                if not np.any(maxima):
                    maxima[255] = 1
                self.assertEqual(_black_white(row[None]), (_stats_ile(minima, .25), _stats_ile(maxima, .75)))

    def test_cpu_sessions_sleep_and_preserve_explicit_runtime_options(self):
        import onnxruntime as ort
        from modules.utils.onnx import make_session
        key = "session.intra_op.allow_spinning"
        for provider in ("CPUExecutionProvider", ("CPUExecutionProvider", {})):
            with patch("modules.utils.onnx.ort.InferenceSession") as create:
                make_session("model.onnx", providers=[provider])
                options = create.call_args.kwargs["sess_options"]
                self.assertEqual(options.get_session_config_entry(key), "0")
        explicit = ort.SessionOptions()
        explicit.add_session_config_entry(key, "1")
        with patch("modules.utils.onnx.ort.InferenceSession"):
            make_session("model.onnx", providers=["CPUExecutionProvider"], sess_options=explicit)
        self.assertEqual(explicit.get_session_config_entry(key), "1")
        with patch("modules.utils.onnx.ort.InferenceSession") as create:
            make_session("model.onnx", providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        with self.assertRaises(RuntimeError):
            create.call_args.kwargs["sess_options"].get_session_config_entry(key)

    def test_overlapping_fills_do_not_reuse_a_mask_from_changed_pixels(self):
        handler = InpaintingHandler.__new__(InpaintingHandler)
        image = np.full((30, 30, 3), 255, np.uint8)
        mask = np.full((30, 30), 255, np.uint8)
        bounds = [(0, 0, 20, 20), (10, 0, 30, 20)]
        blocks = [TextBlock(text_bbox=[3, 3, 7, 7], bubble_bbox=list(b), text_class="text_bubble") for b in bounds]
        handler._get_fast_fill_bounds = Mock(side_effect=lambda block, _image: bounds[blocks.index(block)])
        bubble_masks = [np.ones((20, 20), bool), np.ones((20, 20), bool)]
        handler._get_fast_fill_bubble_masks = Mock(side_effect=[(m, m) for m in bubble_masks])
        handler._get_fast_fill_uniformity_mask = Mock(side_effect=lambda _image, _block, _bounds, crop: crop)
        handler._is_fast_fill_bubble_background_uniform = Mock(return_value=(True, "uniform"))
        used_masks = []
        def fill(cleaned, residual, _block, crop_bounds, _mask, bubble_mask=None):
            used_masks.append(bubble_mask)
            x1, y1, x2, y2 = crop_bounds
            cleaned[0, 15] = 0
            residual[y1:y2, x1:x2] = 0
            return True, "filled"
        handler._fast_fill_block = fill
        with patch("pipeline.inpainting.clip_mask_components_to_bubble", side_effect=lambda crop, *_args, **_kwargs: crop):
            handler._apply_fast_bubble_cleanup(image, mask, blocks)
        self.assertIs(used_masks[0], bubble_masks[0])
        self.assertIsNone(used_masks[1])
        calls = handler._is_fast_fill_bubble_background_uniform.call_args_list
        for index in range(2):
            self.assertIs(calls[index * 2].kwargs["bubble_mask"], bubble_masks[index])
            self.assertIs(calls[index * 2 + 1].kwargs["bubble_mask"], bubble_masks[index])
        self.assertEqual(handler._get_fast_fill_bubble_masks.call_count, 2)
        np.testing.assert_array_equal(image, 255)

    def test_residual_pruning_keeps_large_components_and_counts_removed_pixels(self):
        handler = InpaintingHandler.__new__(InpaintingHandler)
        mask = np.zeros((30, 50), np.uint8)
        mask[1:3, 1:3] = 127
        mask[8:25, 8:30] = 255
        original = mask.copy()
        pruned, count = handler._drop_tiny_residual_components(mask, 20)
        self.assertEqual(count, 4)
        self.assertEqual(int(np.count_nonzero(pruned)), 17 * 22)
        np.testing.assert_array_equal(mask, original)


if __name__ == "__main__":
    unittest.main()
