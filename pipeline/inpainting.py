import numpy as np
import time
import logging
import inspect
from imkit.components import labels_in
import imkit as imk

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QBrush

from modules.utils.device import resolve_device
from modules.utils.image_utils import PreparedBlockMasks, build_block_mask_data, build_bubble_clip_mask, clip_mask_to_bubble, clip_mask_components_to_bubble
from modules.utils.bubble_interior import refine_closed_bubble_interior
from modules.utils.image_statistics import pixel_median, pixel_quantiles
from modules.utils.pipeline_config import inpaint_map, get_config, get_inpainter_backend
from modules.utils.textblock import adjust_text_line_coordinates
from pipeline.inpainting_boxes import merge_overlapping_padded_boxes
from pipeline.webtoon_utils import filter_and_convert_visible_blocks, restore_original_block_coordinates

logger = logging.getLogger(__name__)

FAST_FILL_BUBBLE_INSET = 7
FAST_FILL_UNIFORM_COLOR_TOLERANCE = 12
FAST_FILL_PIXEL_COLOR_TOLERANCE = 20
FAST_FILL_SPATIAL_BLUE_TOLERANCE = 24
FAST_FILL_MIN_UNIFORM_COVERAGE = 0.94


def call_inpaint_image(inpainting_handler, image: np.ndarray, mask: np.ndarray, config, blk_list: list | None = None, prepared_masks: PreparedBlockMasks | None = None):
    inpaint_image = inpainting_handler.inpaint_image
    try:
        parameters = inspect.signature(inpaint_image).parameters
        accepts_blk_list = (
            "blk_list" in parameters
            or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
        )
        accepts_prepared_masks = ("prepared_masks" in parameters or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()))
    except (TypeError, ValueError):
        accepts_blk_list = True
        accepts_prepared_masks = False

    kwargs = {}
    if accepts_blk_list:
        kwargs["blk_list"] = blk_list
    if prepared_masks is not None and accepts_prepared_masks:
        kwargs["prepared_masks"] = prepared_masks
    return inpaint_image(image, mask, config, **kwargs)


class InpaintingHandler:
    """Handles image inpainting functionality."""
    
    def __init__(self, main_page):
        self.main_page = main_page
        self.inpainter_cache = None
        self.cached_inpainter_key = None

    def fork_for_worker(self):
        # Snapshot settings on the batch thread; the cleanup worker never reads widgets.
        settings_page = self.main_page.settings_page
        key = settings_page.get_tool_selection('inpainter')
        backend = get_inpainter_backend(key)
        device = resolve_device(settings_page.is_gpu_enabled(), backend)
        worker = InpaintingHandler(None)
        worker._worker_inpainter_spec = (key, backend, device)
        if self.cached_inpainter_key == key:
            worker.inpainter_cache = self.inpainter_cache
            worker.cached_inpainter_key = key
        return worker

    def adopt_worker_cache(self, worker):
        # Called only after its executor has joined, including failed/cancelled pages.
        if worker.inpainter_cache is not None:
            self.inpainter_cache = worker.inpainter_cache
            self.cached_inpainter_key = worker.cached_inpainter_key

    def _ensure_inpainter(self):
        if self.main_page is None:
            inpainter_key, backend, device = self._worker_inpainter_spec
        else:
            settings_page = self.main_page.settings_page
            inpainter_key = settings_page.get_tool_selection('inpainter')
            backend = get_inpainter_backend(inpainter_key)
            device = resolve_device(settings_page.is_gpu_enabled(), backend)
        if self.inpainter_cache is None or self.cached_inpainter_key != inpainter_key:
            InpainterClass = inpaint_map[inpainter_key]
            logger.info("pre-inpaint: initializing inpainter '%s' on device %s", inpainter_key, device)
            t0 = time.time()
            self.inpainter_cache = InpainterClass(device, backend=backend)
            self.cached_inpainter_key = inpainter_key
            logger.info("pre-inpaint: inpainter initialized in %.2fs", time.time() - t0)
        return self.inpainter_cache

    def manual_inpaint(self):
        image_viewer = self.main_page.image_viewer
        settings_page = self.main_page.settings_page
        mask = image_viewer.get_mask_for_inpainting()
        
        # Handle webtoon mode vs regular mode differently
        mappings = None
        if self.main_page.webtoon_mode:
            # In webtoon mode, use visible area image for inpainting
            image, mappings = image_viewer.get_visible_area_image()
        else:
            # Regular mode - get the full image
            image = image_viewer.get_image_array()

        if image is None or mask is None:
            return None

        config = get_config(settings_page)
        inpaint_blocks = self._get_manual_fast_fill_blocks(mappings)
        inpaint_input_img = self.inpaint_image(image, mask, config, blk_list=inpaint_blocks or None)
        inpaint_input_img = imk.convert_scale_abs(inpaint_input_img) 

        return inpaint_input_img

    def _qimage_to_np(self, qimg: QImage):
        if qimg.width() <= 0 or qimg.height() <= 0:
            return np.zeros((max(1, qimg.height()), max(1, qimg.width())), dtype=np.uint8)
        ptr = qimg.constBits()
        arr = np.array(ptr).reshape(qimg.height(), qimg.bytesPerLine())
        return arr[:, :qimg.width()]

    def _generate_mask_from_saved_strokes(self, strokes: list[dict], image: np.ndarray):
        if image is None or not strokes:
            return None
        height, width = image.shape[:2]
        if width <= 0 or height <= 0:
            return None

        human_qimg = QImage(width, height, QImage.Format_Grayscale8)
        gen_qimg = QImage(width, height, QImage.Format_Grayscale8)
        human_qimg.fill(0)
        gen_qimg.fill(0)

        human_painter = QPainter(human_qimg)
        gen_painter = QPainter(gen_qimg)

        human_painter.setPen(QPen(QColor(255, 255, 255), 1, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        # Auto-generated segmentation paths already represent the automatic
        # mask.  Do not widen their contour when rebuilding saved strokes.
        gen_painter.setPen(QPen(Qt.PenStyle.NoPen))
        human_painter.setBrush(QBrush(QColor(255, 255, 255)))
        gen_painter.setBrush(QBrush(QColor(255, 255, 255)))

        has_any = False
        for stroke in strokes:
            path = stroke.get('path')
            if path is None:
                continue
            brush_hex = QColor(stroke.get('brush', '#00000000')).name(QColor.HexArgb)
            if brush_hex == "#80ff0000":
                gen_painter.drawPath(path)
                has_any = True
                continue

            width_px = max(1, int(stroke.get('width', 25)))
            human_pen = QPen(QColor(255, 255, 255), width_px, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            human_painter.setPen(human_pen)
            human_painter.drawPath(path)
            has_any = True

        human_painter.end()
        gen_painter.end()

        if not has_any:
            return None

        human_mask = self._qimage_to_np(human_qimg)
        gen_mask = self._qimage_to_np(gen_qimg)
        # Match the live canvas: retain only a one-pixel antialiasing halo
        # around hand-painted strokes.
        human_mask = imk.dilate(human_mask, np.ones((3, 3), np.uint8), iterations=1)
        mask = np.where((human_mask > 0) | (gen_mask > 0), 255, 0).astype(np.uint8)
        if np.count_nonzero(mask) == 0:
            return None
        return mask

    def _get_manual_fast_fill_blocks(self, mappings: list[dict] | None = None) -> list:
        blocks = getattr(self.main_page, "blk_list", None) or []
        if not blocks:
            return []
        if not getattr(self.main_page, "webtoon_mode", False):
            return blocks
        if not mappings:
            return []

        visible_blocks = []
        try:
            visible_blocks = filter_and_convert_visible_blocks(
                self.main_page,
                self.main_page.pipeline,
                mappings,
                single_block=False,
            )
            return [
                block.deep_copy() if hasattr(block, "deep_copy") else block
                for block in visible_blocks
            ]
        finally:
            restore_original_block_coordinates(visible_blocks)

    def _get_regular_patches(self, mask: np.ndarray, inpainted_image: np.ndarray):
        contours, _ = imk.find_contours(mask)
        if not contours:
            return []
        boxes = [imk.bounding_rect(c) for c in contours]
        merged_boxes = merge_overlapping_padded_boxes(boxes, inpainted_image.shape, pad=8)
        if len(merged_boxes) < len(boxes):
            logger.info("Inpaint hybrid: merged %d mask contours into %d output patches", len(boxes), len(merged_boxes))
        patches = []
        for x1, y1, x2, y2 in merged_boxes:
            w = x2 - x1
            h = y2 - y1
            patch = inpainted_image[y1:y2, x1:x2]
            patches.append({'bbox': [x1, y1, w, h], 'image': patch.copy()})
        return patches

    def _inpaint_full_image(self, image: np.ndarray, mask: np.ndarray, config):
        if image is None:
            return None
        if mask is None or not np.any(mask):
            return image.copy()
        return self.inpainter_cache(image, mask, config)

    def _inpaint_by_patches(self, image: np.ndarray, mask: np.ndarray, config):
        inpainted_image = image.copy()
        contours, _ = imk.find_contours(mask)
        
        if not contours:
            return inpainted_image

        # 1. Extract and merge bounding boxes
        boxes = [imk.bounding_rect(c) for c in contours]
        merged_boxes = merge_overlapping_padded_boxes(boxes, image.shape)

        # 2. Patch inference
        for x1, y1, x2, y2 in merged_boxes:
            img_patch = image[y1:y2, x1:x2]
            mask_patch = mask[y1:y2, x1:x2]
            
            patch_inpainted = self.inpainter_cache(img_patch, mask_patch, config)
            inpainted_image[y1:y2, x1:x2] = patch_inpainted
            
        return inpainted_image

    def _get_fast_fill_regions(
        self,
        block,
        bounds: tuple[int, int, int, int],
        crop_mask: np.ndarray,
        residual_crop: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray] | tuple[None, None]:
        if getattr(block, "text_class", None) != "text_bubble":
            return None, None
        if crop_mask is None or residual_crop is None:
            return None, None

        masked_region = (crop_mask > 0) & (residual_crop > 0)
        if not np.any(masked_region):
            return None, None

        h, w = crop_mask.shape[:2]
        x1, y1, _, _ = bounds
        background_region = crop_mask == 0

        text_bounds = getattr(block, "xyxy", None)
        if text_bounds is not None:
            tx1, ty1, tx2, ty2 = [int(round(float(v))) for v in text_bounds]
            lx1 = max(0, min(w, tx1 - x1))
            ly1 = max(0, min(h, ty1 - y1))
            lx2 = max(lx1, min(w, tx2 - x1))
            ly2 = max(ly1, min(h, ty2 - y1))
            block_region = np.zeros((h, w), dtype=bool)
            if lx2 > lx1 and ly2 > ly1:
                block_region[ly1:ly2, lx1:lx2] = True
                # When the user stroke falls on the text itself, prefer sampling
                # only from the text block background. When the stroke is elsewhere
                # in the bubble, keep the full bubble background so those strokes
                # can still be fast-filled instead of falling through to NN inpaint.
                masked_in_text = masked_region & block_region
                masked_pixels = int(np.count_nonzero(masked_region))
                masked_in_text_pixels = int(np.count_nonzero(masked_in_text))
                overlap_ratio = (
                    masked_in_text_pixels / float(masked_pixels)
                    if masked_pixels > 0 else 0.0
                )
                if masked_in_text_pixels >= 8 and overlap_ratio >= 0.6:
                    block_background = background_region & block_region
                    if np.count_nonzero(block_background) >= 32:
                        background_region = block_background

        # Drop a thin halo around the mask so antialiased glyph edges do not vote as background.
        halo_kernel = np.ones((3, 3), np.uint8)
        halo = imk.dilate((crop_mask > 0).astype(np.uint8), halo_kernel, iterations=1) > 0
        safe_background = background_region & ~halo
        if np.count_nonzero(safe_background) >= 32:
            background_region = safe_background

        if np.count_nonzero(background_region) < 32:
            return None, None
        return masked_region, background_region

    def _get_fast_fill_bounds(self, block, image: np.ndarray) -> tuple[int, int, int, int] | None:
        base_bounds = getattr(block, "xyxy", None)
        if base_bounds is None or len(base_bounds) < 4:
            return None

        if getattr(block, "text_class", None) == "text_bubble":
            bubble_bounds = getattr(block, "bubble_xyxy", None)
            if bubble_bounds is not None and len(bubble_bounds) >= 4:
                bounds = adjust_text_line_coordinates(bubble_bounds, 10, 10, image)
                return tuple(int(value) for value in bounds)

        bounds = adjust_text_line_coordinates(base_bounds, 10, 10, image)
        return tuple(int(value) for value in bounds)

    @staticmethod
    def _same_bounds(
        lhs: tuple[int, int, int, int] | None,
        rhs: tuple[int, int, int, int] | None,
    ) -> bool:
        if lhs is None or rhs is None:
            return lhs is rhs
        return tuple(int(v) for v in lhs) == tuple(int(v) for v in rhs)

    def _format_block_debug_label(self, block) -> str:
        text_bounds = getattr(block, "xyxy", None)
        bubble_bounds = getattr(block, "bubble_xyxy", None)
        return (
            f"class={getattr(block, 'text_class', None)} "
            f"text={tuple(int(round(float(v))) for v in text_bounds) if text_bounds is not None else None} "
            f"bubble={tuple(int(round(float(v))) for v in bubble_bounds) if bubble_bounds is not None else None}"
        )

    def _summarize_mask_overlap_with_blocks(
        self,
        mask: np.ndarray,
        blk_list: list | None,
        image: np.ndarray,
    ) -> list[str]:
        if mask is None or not np.any(mask) or not blk_list:
            return []

        summaries: list[str] = []
        for idx, block in enumerate(blk_list):
            bounds = self._get_fast_fill_bounds(block, image)
            if bounds is None:
                continue
            x1, y1, x2, y2 = bounds
            overlap = int(np.count_nonzero(mask[y1:y2, x1:x2]))
            if overlap <= 0:
                continue
            summaries.append(
                f"block[{idx}] overlap={overlap} bounds={(x1, y1, x2, y2)} {self._format_block_debug_label(block)}"
            )
        return summaries

    def _estimate_fast_fill_color(
        self,
        crop: np.ndarray,
        masked_region: np.ndarray,
        background_region: np.ndarray,
    ) -> tuple[np.ndarray | None, str]:
        if crop.size == 0 or not np.any(masked_region) or not np.any(background_region):
            return None, "empty-crop-or-regions"

        background_pixels = crop[background_region]
        if background_pixels.shape[0] < 64:
            return None, f"background-too-small:{background_pixels.shape[0]}"

        masked_ratio = float(np.count_nonzero(masked_region)) / float(np.count_nonzero(masked_region | background_region))
        if masked_ratio > 0.90:
            return None, f"masked-ratio-too-high:{masked_ratio:.3f}"

        pixels = background_pixels.reshape(-1, 3)
        pixels_u16 = pixels.astype(np.uint16)
        quantized = pixels_u16 // 16
        keys = (quantized[:, 0] << 8) | (quantized[:, 1] << 4) | quantized[:, 2]
        histogram = np.bincount(keys, minlength=4096)
        unique_keys = np.flatnonzero(histogram)
        counts = histogram[unique_keys]
        if unique_keys.size == 0:
            return None, "no-quantized-clusters"

        min_cluster = max(48, int(pixels.shape[0] * 0.015))
        order = np.argsort(counts)[::-1][:16]
        candidates = []
        for key_index in order:
            count = int(counts[key_index])
            if count < min_cluster:
                continue
            cluster = pixels[keys == unique_keys[key_index]]
            if cluster.size == 0:
                continue
            p10, median, p90 = pixel_quantiles(cluster, [10, 50, 90])
            median = median.astype(np.float32) if cluster.dtype == np.uint8 else pixel_median(cluster)
            spread = p90 - p10
            candidates.append({
                "count": count,
                "coverage": count / float(pixels.shape[0]),
                "median": median,
                "brightness": float(np.mean(median)),
                "spread": float(np.max(spread)),
            })

        if not candidates:
            return None, f"no-candidates:min_cluster={min_cluster}"

        candidates.sort(key=lambda item: item["count"], reverse=True)
        largest = candidates[0]
        bright_candidates = [
            item for item in candidates
            if item["brightness"] >= 150.0 and item["count"] >= max(min_cluster, int(largest["count"] * 0.12))
        ]
        selected = max(bright_candidates, key=lambda item: item["count"]) if bright_candidates else largest

        # Check if the selected color dominates the background region, ignoring dark outlines/borders for light bubbles
        selected_brightness = selected["brightness"]
        if selected_brightness >= 80.0:
            pixel_brightness = 0.299 * pixels[:, 2] + 0.587 * pixels[:, 1] + 0.114 * pixels[:, 0]
            valid_pixels = pixels[pixel_brightness >= 50.0]
        else:
            valid_pixels = pixels

        if valid_pixels.size == 0:
            valid_pixels = pixels

        diff = np.abs(valid_pixels - selected["median"])
        is_close = np.all(diff <= 15, axis=1)
        neighborhood_coverage = np.count_nonzero(is_close) / float(valid_pixels.shape[0])

        if neighborhood_coverage < 0.55:
            return None, f"selected-too-low-coverage:coverage={neighborhood_coverage:.3f}"
        if selected["count"] < 96 and selected["coverage"] < 0.03:
            return None, f"selected-too-small:count={selected['count']},coverage={selected['coverage']:.3f}"
        if selected["spread"] > 48.0:
            return None, f"selected-too-wide:spread={selected['spread']:.3f}"

        return selected["median"], (
            "ok:"
            f"count={selected['count']},coverage={selected['coverage']:.3f},"
            f"brightness={selected['brightness']:.1f},spread={selected['spread']:.1f}"
        )

    def _get_fast_fill_bubble_mask(self, image, block, bounds):
        return self._get_fast_fill_bubble_masks(image, block, bounds)[1]

    def _get_fast_fill_bubble_masks(self, image, block, bounds, prepared_masks=None):
        x1, y1, x2, y2 = bounds
        crop = image[y1:y2, x1:x2]
        approximate = build_bubble_clip_mask(
            crop.shape[:2], bounds, block.bubble_xyxy,
            inset=FAST_FILL_BUBBLE_INSET, image=image, seed_bbox=block.xyxy,
            segmentation=None if prepared_masks is None else prepared_masks.bubble_segmentation(image, block),
        )
        return approximate, None if approximate is None else refine_closed_bubble_interior(crop, approximate)

    @staticmethod
    def _prepare_uniformity(bubble_mask):
        return (imk.erode(bubble_mask, np.ones((3, 3), np.uint8), iterations=3) > 0,
                int(np.count_nonzero(bubble_mask)))

    def _is_fast_fill_bubble_background_uniform(
        self,
        image: np.ndarray,
        block,
        bounds: tuple[int, int, int, int],
        crop_mask: np.ndarray,
        bubble_mask: np.ndarray | None = None,
        uniformity_data=None,
    ) -> tuple[bool, str]:
        """Reject flat fills when the bubble preserves visible underlying artwork."""
        x1, y1, x2, y2 = bounds
        crop = image[y1:y2, x1:x2]
        if crop.size == 0 or crop.ndim != 3 or crop.shape[2] < 3:
            return False, "bubble-background-invalid"

        if bubble_mask is None:
            bubble_mask = self._get_fast_fill_bubble_mask(image, block, bounds)
        if bubble_mask is None:
            return False, "bubble-background-unavailable"

        # First use a halo to remove antialiased glyph edges from the normal
        # bubble-wide sample.
        binary_mask = (crop_mask > 0).astype(np.uint8)
        mask_halo = imk.dilate(
            binary_mask,
            np.ones((5, 5), np.uint8),
            iterations=2,
        ) > 0
        if uniformity_data is None:
            uniformity_data = self._prepare_uniformity(bubble_mask)
        sample_interior, bubble_count = uniformity_data
        sample_region = sample_interior & ~mask_halo
        sample_count = int(np.count_nonzero(sample_region))
        if sample_count < 64:
            return False, f"bubble-background-too-small:{sample_count}"

        pixels = crop[sample_region, :3]
        if pixels.dtype != np.uint8:
            pixels = pixels.astype(np.float32)
        median = pixel_median(pixels)
        close_to_median = np.all(
            np.abs(pixels - median) <= FAST_FILL_PIXEL_COLOR_TOLERANCE,
            axis=1,
        )
        uniform_coverage = float(np.count_nonzero(close_to_median)) / float(sample_count)
        if uniform_coverage < FAST_FILL_MIN_UNIFORM_COVERAGE:
            return False, f"bubble-background-nonuniform:coverage={uniform_coverage:.3f}"

        if bubble_count:
            # Keep grid anchors stable when the recovered contour is inset.
            bx1, by1, bx2, by2 = block.bubble_xyxy
            bubble_y1, bubble_y2 = max(0, int(by1) - y1), min(crop.shape[0], int(by2) - y1)
            bubble_x1, bubble_x2 = max(0, int(bx1) - x1), min(crop.shape[1], int(bx2) - x1)
            spatial_min_count = max(32, int(round(sample_count * 0.015)))
            for grid_y in range(3):
                cell_y1 = bubble_y1 + round(grid_y * (bubble_y2 - bubble_y1) / 3)
                cell_y2 = bubble_y1 + round((grid_y + 1) * (bubble_y2 - bubble_y1) / 3)
                for grid_x in range(3):
                    cell_x1 = bubble_x1 + round(grid_x * (bubble_x2 - bubble_x1) / 3)
                    cell_x2 = bubble_x1 + round((grid_x + 1) * (bubble_x2 - bubble_x1) / 3)
                    cell_region = sample_region[cell_y1:cell_y2, cell_x1:cell_x2]
                    cell_count = int(np.count_nonzero(cell_region))
                    if cell_count < spatial_min_count:
                        continue
                    cell_pixels = crop[cell_y1:cell_y2, cell_x1:cell_x2][cell_region, :3]
                    if cell_pixels.dtype != np.uint8:
                        cell_pixels = cell_pixels.astype(np.float32)
                    cell_median = pixel_median(cell_pixels)
                    shifts = np.abs(cell_median - median)
                    # Chroma ringing in scanned yellow fills primarily affects
                    # blue. Keep the red/green tone checks at their old tolerance.
                    median_shift = float(np.max(shifts))
                    local_coverage = float(np.mean(np.all(
                        np.abs(cell_pixels - median) <= FAST_FILL_SPATIAL_BLUE_TOLERANCE,
                        axis=1,
                    )))
                    if (np.any(shifts[:2] > FAST_FILL_UNIFORM_COLOR_TOLERANCE)
                            or shifts[2] > FAST_FILL_SPATIAL_BLUE_TOLERANCE
                            or local_coverage < 0.80):
                        return False, (
                            "bubble-background-nonuniform:"
                            f"spatial-color-shift={median_shift:.1f},"
                            f"cell={grid_y}:{grid_x},count={cell_count}"
                        )
        # Recovered segmentation can cover enough of a translucent bubble that
        # the outside-mask sample sees only one flat tonal region. For a broad
        # mask, compare its robust source colour with the sampled background.
        # Normal thin glyph masks stay below this coverage gate, so dark text in
        # an otherwise opaque bubble does not create a false translucency signal.
        masked_bubble = bubble_mask & (binary_mask > 0)
        masked_count = int(np.count_nonzero(masked_bubble))
        masked_coverage = masked_count / float(max(1, bubble_count))
        if masked_count >= 64 and masked_coverage >= 0.20:
            masked_median = pixel_median(crop[masked_bubble, :3])
            median_shift = float(np.max(np.abs(masked_median - median)))
            if median_shift > FAST_FILL_UNIFORM_COLOR_TOLERANCE:
                return False, (
                    "bubble-background-nonuniform:"
                    f"expanded-mask-color-shift={median_shift:.1f},"
                    f"mask-coverage={masked_coverage:.3f}"
                )

        return True, (
            "bubble-background-uniform:"
            f"coverage={uniform_coverage:.3f},mask-coverage={masked_coverage:.3f}"
        )

    def _get_prepared_block_mask(self, image, block, prepared_masks):
        cached = None if prepared_masks is None else prepared_masks.get(image, block)
        if cached is not None:
            return cached
        return build_block_mask_data(image, block, require_text_or_translation=False, clip_to_bubble=True)

    def _get_fast_fill_uniformity_mask(
        self,
        image: np.ndarray,
        block,
        bounds: tuple[int, int, int, int],
        fallback_mask: np.ndarray,
        prepared_masks: PreparedBlockMasks | None = None,
    ) -> np.ndarray:
        """Build a block-local mask so GUI stroke dilation cannot hide bubble tones."""
        try:
            block_mask, block_bounds = self._get_prepared_block_mask(image, block, prepared_masks)
        except Exception as exc:
            logger.debug("Inpaint fast-fill: failed to rebuild routing mask: %s", exc)
            return fallback_mask

        if block_mask is None or block_bounds is None or not np.any(block_mask):
            return fallback_mask

        x1, y1, x2, y2 = [int(v) for v in bounds]
        bx1, by1, bx2, by2 = [int(v) for v in block_bounds]
        ix1, iy1 = max(x1, bx1), max(y1, by1)
        ix2, iy2 = min(x2, bx2), min(y2, by2)
        if ix2 <= ix1 or iy2 <= iy1:
            return fallback_mask

        routing_mask = np.zeros_like(fallback_mask)
        routing_mask[iy1 - y1:iy2 - y1, ix1 - x1:ix2 - x1] = block_mask[
            iy1 - by1:iy2 - by1,
            ix1 - bx1:ix2 - bx1,
        ]
        return routing_mask if np.any(routing_mask) else fallback_mask
    def _apply_fast_bubble_cleanup(
        self,
        image: np.ndarray,
        mask: np.ndarray,
        blk_list: list | None,
        prepared_masks: PreparedBlockMasks | None = None,
    ) -> tuple[np.ndarray, np.ndarray, int]:
        if image is None or mask is None or not np.any(mask) or not blk_list:
            return image.copy(), mask.copy(), 0

        cleaned_image = image.copy()
        residual_mask = mask.copy()
        cleaned_blocks = 0
        cleaned_bubble_blocks = []

        for idx, block in enumerate(blk_list):
            if getattr(block, "xyxy", None) is None or len(block.xyxy) < 4:
                continue
            if getattr(block, "text_class", None) != "text_bubble" or getattr(block, "bubble_xyxy", None) is None:
                continue
            bounds = self._get_fast_fill_bounds(block, image)
            if bounds is None:
                continue
            x1, y1, x2, y2 = bounds
            residual_crop = residual_mask[y1:y2, x1:x2]
            if not np.any(residual_crop):
                continue
            crop_mask = np.where(residual_crop > 0, 255, 0).astype(np.uint8)
            if prepared_masks is None:
                bubble_clip, bubble_mask = self._get_fast_fill_bubble_masks(image, block, bounds)
            else:
                bubble_clip, bubble_mask = self._get_fast_fill_bubble_masks(image, block, bounds, prepared_masks)
            uniformity_data = None if bubble_mask is None else self._prepare_uniformity(bubble_mask)
            background_is_uniform, uniformity_reason = self._is_fast_fill_bubble_background_uniform(
                image, block, bounds, crop_mask, bubble_mask=bubble_mask, uniformity_data=uniformity_data
            )
            if background_is_uniform:
                uniformity_mask = self._get_fast_fill_uniformity_mask(
                    image,
                    block,
                    bounds,
                    crop_mask,
                    prepared_masks,
                )
                # Both gates use the same source pixels and bubble interior.
                # A different routing mask still needs its independent check.
                if not np.array_equal(uniformity_mask, crop_mask):
                    background_is_uniform, uniformity_reason = self._is_fast_fill_bubble_background_uniform(
                        image, block, bounds, uniformity_mask, bubble_mask=bubble_mask, uniformity_data=uniformity_data
                    )
            if not background_is_uniform:
                logger.info("Inpaint fast-fill: block[%d] routed to NN (%s)", idx, uniformity_reason)
                continue

            if getattr(block, "text_class", None) == "text_bubble" and getattr(block, "bubble_xyxy", None) is not None:
                crop_mask = clip_mask_components_to_bubble(
                    crop_mask,
                    bounds,
                    block.bubble_xyxy,
                    inset=FAST_FILL_BUBBLE_INSET,
                    image=image,
                    seed_bbox=block.xyxy,
                    bubble_clip=bubble_clip,
                )
                
            initial_overlap = int(np.count_nonzero(crop_mask))
            if initial_overlap <= 0:
                continue
            # Segmentation also reads a five-pixel margin around the bubble;
            # the ten-pixel bounds include that margin. Reuse only while the
            # entire source region is unchanged by earlier overlapping fills.
            reusable_mask = bubble_mask if np.array_equal(cleaned_image[y1:y2, x1:x2], image[y1:y2, x1:x2]) else None
            success, reason = self._fast_fill_block(cleaned_image, residual_mask, block, bounds, crop_mask, bubble_mask=reusable_mask)
            if not success:
                fallback_mask, fallback_bounds = self._get_prepared_block_mask(image, block, prepared_masks)
                if fallback_mask is None or fallback_bounds is None:
                    logger.info(
                        "Inpaint fast-fill: block[%d] failed without fallback mask (%s) overlap=%d reason=%s",
                        idx,
                        self._format_block_debug_label(block),
                        initial_overlap,
                        reason,
                    )
                    continue
                success, fallback_reason = self._fast_fill_block(
                    cleaned_image,
                    residual_mask,
                    block,
                    fallback_bounds,
                    fallback_mask,
                )
                if not success:
                    logger.info(
                        "Inpaint fast-fill: block[%d] failed (%s) overlap=%d primary=%s fallback=%s fallback_bounds=%s",
                        idx,
                        self._format_block_debug_label(block),
                        initial_overlap,
                        reason,
                        fallback_reason,
                        fallback_bounds,
                    )
                    continue
                reason = f"fallback:{fallback_reason}"

                # If fallback only covered the text region, retry the wider bubble
                # bounds against the remaining residual. That catches user brush
                # strokes on bubble background after the text itself has been cleared.
                if not self._same_bounds(bounds, fallback_bounds):
                    retry_crop = residual_mask[y1:y2, x1:x2]
                    if np.any(retry_crop):
                        retry_mask = np.where(retry_crop > 0, 255, 0).astype(np.uint8)
                        retry_success, retry_reason = self._fast_fill_block(
                            cleaned_image,
                            residual_mask,
                            block,
                            bounds,
                            retry_mask,
                        )
                        if retry_success:
                            reason = f"{reason}+retry:{retry_reason}"
                        else:
                            reason = f"{reason}+retry_failed:{retry_reason}"

            cleaned_blocks += 1
            cleaned_bubble_blocks.append((block, bounds, bubble_mask))
            remaining_overlap = int(np.count_nonzero(residual_mask[y1:y2, x1:x2]))
            logger.info(
                "Inpaint fast-fill: block[%d] cleaned overlap=%d remaining=%d bounds=%s %s reason=%s",
                idx,
                initial_overlap,
                remaining_overlap,
                bounds,
                self._format_block_debug_label(block),
                reason,
            )

        if cleaned_blocks:
            bubble_scope = np.zeros(mask.shape, dtype=bool)
            bubble_allowed = np.zeros(mask.shape, dtype=bool)
            for _bubble_block, bubble_bounds, bubble_clip in cleaned_bubble_blocks:
                bx1, by1, bx2, by2 = bubble_bounds
                bubble_scope[by1:by2, bx1:bx2] = True
                if bubble_clip is not None:
                    bubble_allowed[by1:by2, bx1:bx2] |= bubble_clip
            spill = (residual_mask > 0) & bubble_scope & ~bubble_allowed
            if np.any(spill):
                residual_mask[spill] = 0
        return cleaned_image, residual_mask, cleaned_blocks

    def _fast_fill_block(
        self,
        cleaned_image: np.ndarray,
        residual_mask: np.ndarray,
        block,
        bounds: tuple[int, int, int, int],
        crop_mask: np.ndarray,
        bubble_mask: np.ndarray | None = None,
    ) -> tuple[bool, str]:
        x1, y1, x2, y2 = bounds
        crop = cleaned_image[y1:y2, x1:x2]
        residual_crop = residual_mask[y1:y2, x1:x2]
        masked_region, background_region = self._get_fast_fill_regions(block, bounds, crop_mask, residual_crop)
        if masked_region is None or background_region is None:
            return False, "invalid-regions"

        if getattr(block, "text_class", None) == "text_bubble" and getattr(block, "bubble_xyxy", None) is not None:
            if bubble_mask is None:
                bubble_mask = self._get_fast_fill_bubble_mask(cleaned_image, block, bounds)
            if bubble_mask is not None:
                background_region = background_region & bubble_mask

        fill_color, color_reason = self._estimate_fast_fill_color(crop, masked_region, background_region)
        if fill_color is None:
            return False, color_reason

        fill_region = self._get_associated_residual_components(residual_crop, masked_region)
        applied_region = fill_region
        
        if getattr(block, "text_class", None) == "text_bubble" and getattr(block, "bubble_xyxy", None) is not None:
            if bubble_mask is not None:
                num_labels, labeled_fill = imk.connected_components(fill_region, connectivity=4)
                overlapping_labels = np.unique(labeled_fill[bubble_mask])
                keep_labels = overlapping_labels[overlapping_labels > 0]
                if keep_labels.size > 0:
                    # Saved segmentation strokes can bridge into a neighbouring, overlapping
                    # bubble after dilation. Only paint the pixels inside this bubble; leave
                    # the rest in the residual for the neighbouring bubble's cleanup pass.
                    applied_region = labels_in(labeled_fill, keep_labels, num_labels) & bubble_mask
                else:
                    applied_region = np.zeros_like(fill_region)
        else:
            bubble_mask = None

        soft_mask = imk.gaussian_blur(applied_region.astype(np.uint8) * 255, 1.0).astype(np.float32) / 255.0
        soft_mask = np.clip(soft_mask, 0.0, 1.0)[..., np.newaxis]
        
        if bubble_mask is not None:
            soft_mask *= bubble_mask[..., np.newaxis]
        crop_f = crop.astype(np.float32)
        fill_rgb = np.asarray(fill_color, dtype=np.float32).reshape(1, 1, -1)
        np.multiply(crop_f, 1.0 - soft_mask, out=crop_f)
        crop_f += fill_rgb * soft_mask
        np.round(crop_f, out=crop_f)
        np.clip(crop_f, 0, 255, out=crop_f)
        cleaned_image[y1:y2, x1:x2] = crop_f.astype(np.uint8)
        residual_crop[applied_region] = 0
        return True, color_reason

    def _get_associated_residual_components(self, residual_crop: np.ndarray, masked_region: np.ndarray) -> np.ndarray:
        residual_binary = residual_crop > 0
        if not np.any(residual_binary):
            return masked_region

        num_labels, labels = imk.connected_components(
            residual_binary,
            connectivity=8,
        )
        if num_labels <= 1:
            return residual_binary > 0

        near_mask = imk.dilate(
            masked_region > 0,
            np.ones((17, 17), np.uint8),
            iterations=1,
        ) > 0
        overlap = near_mask & (labels > 0)
        overlap_labels = np.unique(labels[overlap])
        if overlap_labels.size == 0:
            return masked_region

        return labels_in(labels, overlap_labels, num_labels)

    def _drop_tiny_residual_components(self, mask: np.ndarray, max_component_area: int = 256) -> tuple[np.ndarray, int]:
        if mask is None or not np.any(mask):
            return mask, 0

        binary = (mask > 0).astype(np.uint8)
        num_labels, labels, stats, _centroids = imk.connected_components_with_stats(
            binary,
            connectivity=8,
            compute_centroids=False,
        )
        if num_labels <= 1:
            return mask, 0

        pruned = mask.copy()
        small = stats[:, imk.CC_STAT_AREA] <= max_component_area
        small[0] = False
        dropped = small[labels]
        dropped_pixels = int(np.count_nonzero(pruned[dropped]))
        pruned[dropped] = 0

        return pruned, dropped_pixels

    @staticmethod
    def _residual_bounds(mask):
        active = mask > 0
        rows = np.flatnonzero(np.any(active, axis=1))
        if not rows.size:
            return None
        cols = np.flatnonzero(np.any(active, axis=0))
        return int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1

    def _residual_component_summary(self, mask: np.ndarray, bounds=None) -> tuple[int, int, tuple[int, int, int, int] | None]:
        if mask is None or not np.any(mask):
            return 0, 0, None

        bounds = self._residual_bounds(mask) if bounds is None else bounds
        if bounds is None:
            return 0, 0, None
        x0, y0, x2, y2 = bounds
        binary = mask[y0:y2, x0:x2] > 0
        num_labels, _labels, stats, _centroids = imk.connected_components_with_stats(
            binary,
            connectivity=8,
            compute_centroids=False,
        )
        if num_labels <= 1:
            return 0, 0, None

        areas = stats[1:, imk.CC_STAT_AREA]
        largest_offset = int(np.argmax(areas))
        label = largest_offset + 1
        x = int(stats[label, imk.CC_STAT_LEFT]) + x0
        y = int(stats[label, imk.CC_STAT_TOP]) + y0
        w = int(stats[label, imk.CC_STAT_WIDTH])
        h = int(stats[label, imk.CC_STAT_HEIGHT])
        return num_labels - 1, int(stats[label, imk.CC_STAT_AREA]), (x, y, w, h)

    def inpaint_image(self, image: np.ndarray, mask: np.ndarray, config, blk_list: list | None = None, prepared_masks: PreparedBlockMasks | None = None) -> np.ndarray:
        """
        Intelligently chooses between full-image and patch-based inpainting
        based on image size, number of text blocks, and total mask area.
        """
        if image is None:
            return None
        if mask is None or not np.any(mask):
            return image.copy()

        working_image, working_mask, cleaned_blocks = self._apply_fast_bubble_cleanup(image, mask, blk_list, prepared_masks)
        if cleaned_blocks:
            logger.info("Inpaint hybrid: fast-cleaned %d bubble blocks", cleaned_blocks)
        if working_mask is None or not np.any(working_mask):
            return working_image

        residual_bounds = self._residual_bounds(working_mask)
        if residual_bounds is None:
            return working_image
        rx1, ry1, rx2, ry2 = residual_bounds
        contours, _ = imk.find_contours(working_mask[ry1:ry2, rx1:rx2])
        contours = [contour + np.asarray([rx1, ry1], dtype=contour.dtype) for contour in contours]
        if not contours:
            return working_image

        if cleaned_blocks:
            component_count, largest_area, largest_bbox = self._residual_component_summary(working_mask, residual_bounds)
            overlap_summary = self._summarize_mask_overlap_with_blocks(working_mask, blk_list, image)
            logger.info(
                "Inpaint hybrid: residual mask remains after fast cleanup; running NN inpainting "
                "(components=%d, largest_area=%d, largest_bbox=%s, overlaps=%s)",
                component_count,
                largest_area,
                largest_bbox,
                overlap_summary[:5],
            )

        if getattr(self, "main_page", None) is not None or getattr(self, "inpainter_cache", None) is None:
            self._ensure_inpainter()

        if getattr(self.inpainter_cache, "force_full_image_inpainting", False):
            logger.info("Inpaint hybrid: FULL-IMAGE forced by inpainter")
            return self._inpaint_full_image(working_image, working_mask, config)

        boxes = [imk.bounding_rect(c) for c in contours]
        merged_boxes = merge_overlapping_padded_boxes(boxes, working_image.shape)
        num_patches = len(merged_boxes)

        if num_patches == 0:
            return working_image

        # Calculate mathematically modeled cost comparison:
        # 1. Calculate the scaled dimension of the full image based on actual configuration
        h_img, w_img = working_image.shape[:2]
        hd_strategy = getattr(config, "hd_strategy", "Resize")
        if hd_strategy == "Resize":
            max_size = getattr(config, "hd_strategy_resize_limit", 1024)
        elif hd_strategy == "Original":
            max_size = max(h_img, w_img)
        else:
            max_size = 1024  # Fallback 

        scale = min(1.0, max_size / max(h_img, w_img))
        full_w = max(1, int(round(w_img * scale)))
        full_h = max(1, int(round(h_img * scale)))
        full_pixels = full_w * full_h

        # 2. Calculate the cumulative effective pixels processed by all patches,
        # accounting for minimum dimensions (128px) and padding modules (8px).
        total_patch_pixels = 0
        for x1, y1, x2, y2 in merged_boxes:
            w = max(0, x2 - x1)
            h = max(0, y2 - y1)
            eff_w = max(128, int(np.ceil(w / 8.0) * 8))
            eff_h = max(128, int(np.ceil(h / 8.0) * 8))
            total_patch_pixels += eff_w * eff_h

        # 3. Add a cost penalty for session run overhead (approx. 50,000 pixels worth of CPU/GPU time per extra patch)
        session_overhead_penalty = (num_patches - 1) * 50000
        estimated_patch_cost = total_patch_pixels + session_overhead_penalty

        # Choose full-image if the estimated patch cost exceeds the full-image cost
        use_patches = estimated_patch_cost < full_pixels
        area_ratio = (sum((x2 - x1) * (y2 - y1) for x1, y1, x2, y2 in merged_boxes)) / (w_img * h_img)

        if use_patches:
            logger.info(
                "Inpaint hybrid: PATCH-BASED (patches=%d, ratio=%.2f%%, size=%dx%d)",
                num_patches, area_ratio * 100, w_img, h_img
            )
            return self._inpaint_by_patches(working_image, working_mask, config)
        else:
            logger.info(
                "Inpaint hybrid: FULL-IMAGE (patches=%d, ratio=%.2f%%, size=%dx%d)",
                num_patches, area_ratio * 100, w_img, h_img
            )
            return self._inpaint_full_image(working_image, working_mask, config)

    def inpaint_page_from_saved_strokes(self, image: np.ndarray, strokes: list[dict], blk_list: list | None = None):
        mask = self._generate_mask_from_saved_strokes(strokes, image)
        if mask is None:
            return []
        config = get_config(self.main_page.settings_page)
        inpainted = self.inpaint_image(image, mask, config, blk_list=blk_list or None)
        inpainted = imk.convert_scale_abs(inpainted)
        return self._get_regular_patches(mask, inpainted)

    def inpaint_complete(self, patch_list):
        # Handle webtoon mode vs regular mode
        if self.main_page.webtoon_mode:
            # In webtoon mode, group patches by page and apply them
            patches_by_page = {}
            for patch in patch_list:
                if 'page_index' in patch and 'file_path' in patch:
                    file_path = patch['file_path']
                    
                    if file_path not in patches_by_page:
                        patches_by_page[file_path] = []
                    
                    # Remove page-specific keys for the patch command but keep scene_pos for webtoon mode
                    clean_patch = {
                        'bbox': patch['bbox'],
                        'image': patch['image']
                    }
                    # Add scene position info for webtoon mode positioning
                    if 'scene_pos' in patch:
                        clean_patch['scene_pos'] = patch['scene_pos']
                        clean_patch['page_index'] = patch['page_index']
                    patches_by_page[file_path].append(clean_patch)
            
            # Apply patches to each page
            for file_path, patches in patches_by_page.items():
                self.main_page.image_ctrl.on_inpaint_patches_processed(patches, file_path)
        else:
            # Regular mode - original behavior
            self.main_page.apply_inpaint_patches(patch_list)
        
        if self.main_page.webtoon_mode:
            # Lazy loading keeps paths from neighbouring pages in the scene.
            # Clearing them all also persists an empty state when those pages
            # unload, losing segmentation that was never inpainted.
            painted_rects = []
            for patch in patch_list:
                scene_pos = patch.get('scene_pos')
                bbox = patch.get('bbox')
                if scene_pos is not None and bbox is not None:
                    painted_rects.append(QRectF(scene_pos[0], scene_pos[1], bbox[2], bbox[3]))
            self.main_page.image_viewer.drawing_manager.clear_brush_strokes_in_scene_rects(painted_rects)
        else:
            self.main_page.image_viewer.clear_brush_strokes()
        self.main_page.undo_group.activeStack().endMacro()  
        # get_best_render_area(self.main_page.blk_list, original_image, inpainted)    

    def get_inpainted_patches(self, mask: np.ndarray, inpainted_image: np.ndarray):
        # slice mask into bounding boxes
        contours, _ = imk.find_contours(mask)
        patches = []
        # Handle webtoon mode vs regular mode
        if self.main_page.webtoon_mode:
            # In webtoon mode, we need to map patches back to their respective pages
            visible_image, mappings = self.main_page.image_viewer.get_visible_area_image()
            if visible_image is None or not mappings:
                return patches
                
            for i, c in enumerate(contours):
                x, y, w, h = imk.bounding_rect(c)
                patch_bottom = y + h

                # Find all pages that this patch overlaps with
                overlapping_mappings = []
                for mapping in mappings:
                    if (y < mapping['combined_y_end'] and patch_bottom > mapping['combined_y_start']):
                        overlapping_mappings.append(mapping)
                
                if not overlapping_mappings:
                    continue
                    
                # If patch spans multiple pages, clip and redistribute
                for mapping in overlapping_mappings:
                    # Calculate the intersection with this page
                    clip_top = max(y, mapping['combined_y_start'])
                    clip_bottom = min(patch_bottom, mapping['combined_y_end'])
                    
                    if clip_bottom <= clip_top:
                        continue
                        
                    # Extract the portion of the patch for this page
                    clipped_patch = inpainted_image[clip_top:clip_bottom, x:x+w]
                    
                    # Convert coordinates back to page-local coordinates
                    page_local_y = clip_top - mapping['combined_y_start'] + mapping['page_crop_top']
                    clipped_height = clip_bottom - clip_top
                    
                    # Calculate the correct scene position by converting from visible area coordinates to scene coordinates
                    scene_y = mapping['scene_y_start'] + (clip_top - mapping['combined_y_start'])
                    
                    patches.append({
                        'bbox': [x, int(page_local_y), w, clipped_height],
                        'image': clipped_patch.copy(),
                        'page_index': mapping['page_index'],
                        'file_path': self.main_page.image_files[mapping['page_index']],
                        'scene_pos': [x, scene_y]  # Store correct scene position for webtoon mode
                    })
        else:
            # Regular mode - original behavior
            boxes = [imk.bounding_rect(c) for c in contours]
            merged_boxes = merge_overlapping_padded_boxes(boxes, inpainted_image.shape, pad=8)
            if len(merged_boxes) < len(boxes):
                logger.info("Inpaint hybrid: merged %d mask contours into %d output patches", len(boxes), len(merged_boxes))
            for x1, y1, x2, y2 in merged_boxes:
                w = x2 - x1
                h = y2 - y1
                patch = inpainted_image[y1:y2, x1:x2]
                patches.append({
                    'bbox': [x1, y1, w, h],
                    'image': patch.copy(),
                })
                
        return patches
    
    def inpaint(self):
        mask = self.main_page.image_viewer.get_mask_for_inpainting()
        painted = self.manual_inpaint()              
        patches = self.get_inpainted_patches(mask, painted)
        return patches         
