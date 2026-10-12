import numpy as np
import base64
import imkit as imk
from imkit.components import labels_in
from PySide6.QtGui import QColor
from typing import Any

from modules.utils.textblock import TextBlock
from modules.detection.utils.content import get_inpaint_mask


class PreparedBlockMasks:
    """Block masks owned by one cleanup call over an unchanged source image."""

    def __init__(self, image: np.ndarray):
        self.image = image
        self.entries = {}

    @staticmethod
    def _geometry(block):
        bubble = getattr(block, "bubble_xyxy", None)
        return (tuple(block.xyxy), None if bubble is None else tuple(bubble),
                getattr(block, "text_class", None))

    def store(self, image, block, padding, mask, bounds):
        if image is self.image:
            self.entries[id(block)] = (block, self._geometry(block), padding, mask, bounds)

    def get(self, image, block, padding=5):
        entry = self.entries.get(id(block))
        if image is not self.image or entry is None:
            return None
        owner, geometry, saved_padding, mask, bounds = entry
        if owner is not block or geometry != self._geometry(block) or saved_padding != padding:
            return None
        # Callers may modify a fallback mask; keep the prepared original intact.
        return (None if mask is None else mask.copy()), bounds


def build_bubble_clip_mask(
    mask_shape: tuple[int, int],
    bounds: tuple[int, int, int, int],
    bubble_xyxy,
    *,
    inset: int,
    image: np.ndarray | None = None,
    seed_bbox: tuple[int, int, int, int] | None = None,
) -> np.ndarray | None:
    if bubble_xyxy is None or len(bubble_xyxy) < 4:
        return None

    x1, y1, x2, y2 = [int(v) for v in bounds]
    bx1, by1, bx2, by2 = [int(v) for v in bubble_xyxy[:4]]
    
    # Calculate relative coordinates for fallback ellipse
    bx1_rel = bx1 + inset - x1
    by1_rel = by1 + inset - y1
    bx2_rel = bx2 - inset - x1
    by2_rel = by2 - inset - y1

    height, width = mask_shape[:2]
    
    use_fallback = True
    
    if image is not None:
        try:
            # Let's perform bubble segmentation!
            H, W = image.shape[:2]
            
            # Crop bubble region with a safety margin to avoid boundary effects
            margin = 5
            crop_y1 = max(0, by1 - margin)
            crop_y2 = min(H, by2 + margin)
            crop_x1 = max(0, bx1 - margin)
            crop_x2 = min(W, bx2 + margin)
            
            bubble_crop = image[crop_y1:crop_y2, crop_x1:crop_x2]
            
            # Convert to grayscale
            if bubble_crop.ndim == 3:
                gray = (0.299 * bubble_crop[..., 2] + 0.587 * bubble_crop[..., 1] + 0.114 * bubble_crop[..., 0]).astype(np.uint8)
            else:
                gray = bubble_crop.copy()
                
            # Define seed region relative to crop
            if seed_bbox is not None:
                sx1, sy1, sx2, sy2 = [int(v) for v in seed_bbox[:4]]
            else:
                # Fallback seed to center of bubble
                sx1 = (bx1 + bx2) // 2 - 5
                sx2 = (bx1 + bx2) // 2 + 5
                sy1 = (by1 + by2) // 2 - 5
                sy2 = (by1 + by2) // 2 + 5
                
            seed_y1_rel = max(0, sy1 - crop_y1)
            seed_y2_rel = min(crop_y2 - crop_y1, sy2 - crop_y1)
            seed_x1_rel = max(0, sx1 - crop_x1)
            seed_x2_rel = min(crop_x2 - crop_x1, sx2 - crop_x1)
            
            seed_region = gray[seed_y1_rel:seed_y2_rel, seed_x1_rel:seed_x2_rel]
            
            if seed_region.size > 0:
                # Find the dominant background color inside the seed area
                hist, bin_edges = np.histogram(seed_region, bins=16, range=(0, 256))
                max_bin = np.argmax(hist)
                bg_val = (bin_edges[max_bin] + bin_edges[max_bin+1]) / 2.0
                
                tolerance = 20
                bg_mask = np.abs(gray - bg_val) <= tolerance
                
                num_labels, labeled = imk.connected_components(bg_mask, connectivity=4)
                
                # Find all labels that appear in the seed_bbox
                seed_pixels_mask = bg_mask[seed_y1_rel:seed_y2_rel, seed_x1_rel:seed_x2_rel]
                seed_labels = labeled[seed_y1_rel:seed_y2_rel, seed_x1_rel:seed_x2_rel][seed_pixels_mask]
                unique_labels = np.unique(seed_labels)
                unique_labels = unique_labels[unique_labels > 0]
                
                if unique_labels.size > 0:
                    bubble_mask = labels_in(labeled, unique_labels, num_labels)
                    
                    # The bubble box inside the crop is at:
                    b_y1_rel = by1 - crop_y1
                    b_y2_rel = by2 - crop_y1
                    b_x1_rel = bx1 - crop_x1
                    b_x2_rel = bx2 - crop_x1
                    
                    # Extract border pixels of the segmented bubble mask to check touch ratio
                    border_mask_pixels = []
                    if 0 <= b_y1_rel < bubble_mask.shape[0]:
                        border_mask_pixels.extend(bubble_mask[b_y1_rel, max(0, b_x1_rel):min(bubble_mask.shape[1], b_x2_rel)])
                    if 0 <= b_y2_rel - 1 < bubble_mask.shape[0]:
                        border_mask_pixels.extend(bubble_mask[b_y2_rel - 1, max(0, b_x1_rel):min(bubble_mask.shape[1], b_x2_rel)])
                    if 0 <= b_x1_rel < bubble_mask.shape[1]:
                        border_mask_pixels.extend(bubble_mask[max(0, b_y1_rel):min(bubble_mask.shape[0], b_y2_rel), b_x1_rel])
                    if 0 <= b_x2_rel - 1 < bubble_mask.shape[1]:
                        border_mask_pixels.extend(bubble_mask[max(0, b_y1_rel):min(bubble_mask.shape[0], b_y2_rel), b_x2_rel - 1])
                        
                    border_mask_pixels = np.array(border_mask_pixels)
                    if border_mask_pixels.size > 0:
                        touch_ratio = np.mean(border_mask_pixels)
                    else:
                        touch_ratio = 0.0
                        
                    # If the segmented mask touches more than 50% of the bubble border,
                    # it means it leaked to the outside (no outline/boundary contained it).
                    if touch_ratio < 0.5:
                        use_fallback = False
                        
                    if not use_fallback:
                        # Fill holes to include text and ink inside the bubble
                        bubble_mask = imk.close_holes(bubble_mask)
                        
                        # Apply inset by eroding the mask. For the segmented path, we cap the
                        # inset to 2 pixels to keep the mask close to the outline without touching it.
                        seg_inset = min(2, inset)
                        if seg_inset > 0:
                            struct_elem = imk.get_structuring_element(imk.MORPH_CROSS, (3, 3))
                            bubble_mask = imk.erode(bubble_mask.astype(np.uint8) * 255, struct_elem, iterations=seg_inset) > 0
                            
                        # Now map back to the coordinate space of bounds
                        final_clip = np.zeros(mask_shape, dtype=bool)
                        
                        # Calculate overlap between bounds and crop
                        overlap_y1 = max(y1, crop_y1)
                        overlap_y2 = min(y2, crop_y2)
                        overlap_x1 = max(x1, crop_x1)
                        overlap_x2 = min(x2, crop_x2)
                        
                        if overlap_y2 > overlap_y1 and overlap_x2 > overlap_x1:
                            # slice in final_clip
                            f_y1 = overlap_y1 - y1
                            f_y2 = overlap_y2 - y1
                            f_x1 = overlap_x1 - x1
                            f_x2 = overlap_x2 - x1
                            
                            # slice in bubble_mask
                            b_y1 = overlap_y1 - crop_y1
                            b_y2 = overlap_y2 - crop_y1
                            b_x1 = overlap_x1 - crop_x1
                            b_x2 = overlap_x2 - crop_x1
                            
                            final_clip[f_y1:f_y2, f_x1:f_x2] = bubble_mask[b_y1:b_y2, b_x1:b_x2]

                        cy_grid2, cx_grid2 = np.ogrid[:height, :width]
                        ellipse_cx2 = (bx1_rel + bx2_rel) / 2.0
                        ellipse_cy2 = (by1_rel + by2_rel) / 2.0
                        rx2 = max(1.0, (bx2_rel - bx1_rel) / 2.0)
                        ry2 = max(1.0, (by2_rel - by1_rel) / 2.0)
                        ellipse_clip = (((cx_grid2 - ellipse_cx2) / rx2) ** 2 + ((cy_grid2 - ellipse_cy2) / ry2) ** 2) <= 1.0

                        # A translucent bubble can contain several disconnected
                        # tonal regions, so flood-filling from the text seed may
                        # cover only part of its interior. Recover the inset
                        # ellipse only around the detected text. Keeping this
                        # fallback inside the text envelope preserves the strict
                        # bubble-outline containment introduced in 92c9825.
                        if seed_bbox is not None:
                            seed_padding = 2
                            seed_x1 = max(0, sx1 - seed_padding - x1)
                            seed_y1 = max(0, sy1 - seed_padding - y1)
                            seed_x2 = min(width, sx2 + seed_padding - x1)
                            seed_y2 = min(height, sy2 + seed_padding - y1)
                            seed_envelope = np.zeros(mask_shape, dtype=bool)
                            if seed_x2 > seed_x1 and seed_y2 > seed_y1:
                                seed_envelope[seed_y1:seed_y2, seed_x1:seed_x2] = True
                                return final_clip | (ellipse_clip & seed_envelope)

                        return final_clip
        except Exception as e:
            # Fall back to ellipse on any error
            pass

    cy_grid, cx_grid = np.ogrid[:height, :width]
    ellipse_cx = (bx1_rel + bx2_rel) / 2.0
    ellipse_cy = (by1_rel + by2_rel) / 2.0
    rx = max(1.0, (bx2_rel - bx1_rel) / 2.0)
    ry = max(1.0, (by2_rel - by1_rel) / 2.0)
    return (((cx_grid - ellipse_cx) / rx) ** 2 + ((cy_grid - ellipse_cy) / ry) ** 2) <= 1.0


def clip_mask_to_bubble(
    mask: np.ndarray,
    bounds: tuple[int, int, int, int],
    bubble_xyxy,
    *,
    inset: int,
    image: np.ndarray | None = None,
    seed_bbox=None,
) -> np.ndarray:
    bubble_clip = build_bubble_clip_mask(
        mask.shape[:2],
        bounds,
        bubble_xyxy,
        inset=inset,
        image=image,
        seed_bbox=seed_bbox,
    )
    if bubble_clip is None:
        return mask
    return np.where(bubble_clip, mask, 0).astype(mask.dtype, copy=False)

def clip_mask_components_to_bubble(
    mask: np.ndarray,
    bounds: tuple[int, int, int, int],
    bubble_xyxy,
    *,
    inset: int,
    image: np.ndarray | None = None,
    seed_bbox=None,
    dilate_kernel_size: int = 0,
    dilate_iterations: int = 1,
    bubble_clip: np.ndarray | None = None,
) -> np.ndarray:
    """
    Clips a mask to a speech bubble by filtering connected components.
    
    1. Builds the bubble clip mask.
    2. Labels the connected components of the input mask.
    3. Keeps only components that overlap with the bubble clip mask (fully preserving their pixels).
    4. If dilate_kernel_size > 0, dilates the kept components and clips the dilated area to the bubble clip mask
       while unioning/preserving the original undilated kept components.
    """
    if bubble_clip is None:
        bubble_clip = build_bubble_clip_mask(
            mask.shape[:2],
            bounds,
            bubble_xyxy,
            inset=inset,
            image=image,
            seed_bbox=seed_bbox,
        )
    if bubble_clip is None:
        if dilate_kernel_size > 0:
            dil_kernel = np.ones((dilate_kernel_size, dilate_kernel_size), np.uint8)
            return imk.dilate(mask, dil_kernel, iterations=dilate_iterations)
        return mask

    num_labels, labeled_text = imk.connected_components(mask > 0, connectivity=4)
    overlapping_labels = np.unique(labeled_text[bubble_clip])
    keep_labels = overlapping_labels[overlapping_labels > 0]

    if keep_labels.size == 0:
        return np.zeros_like(mask)

    kept_mask = labels_in(labeled_text, keep_labels, num_labels)
    kept_mask_clipped = kept_mask & bubble_clip

    if dilate_kernel_size > 0:
        dil_kernel = np.ones((dilate_kernel_size, dilate_kernel_size), np.uint8)
        dilated = imk.dilate(kept_mask_clipped.astype(np.uint8) * 255, dil_kernel, iterations=dilate_iterations)
        final_mask = np.where(bubble_clip, dilated, 0).astype(np.uint8)
        return np.bitwise_or(final_mask, (kept_mask_clipped * 255).astype(np.uint8)).astype(mask.dtype, copy=False)
    else:
        return (kept_mask_clipped * 255).astype(mask.dtype, copy=False)

def rgba2hex(rgba_list):
    r,g,b,a = [int(num) for num in rgba_list]
    return "#{:02x}{:02x}{:02x}{:02x}".format(r, g, b, a)

def encode_image_array(img_array: np.ndarray):
    img_bytes = imk.encode_image(img_array, ".png")
    return base64.b64encode(img_bytes).decode('utf-8')

def get_smart_text_color(
    detected_color: tuple|str,
    setting_color: QColor
    ) -> QColor:
    """
    Determines the best text color to use based on the detected color from the image
    and the user's preferred setting color.

    Policy:
      - If detection succeeded, use the detected colour (it came from
        actual pixel analysis and is most likely correct).
      - If detection is empty / invalid, fall back to the user setting.
    """
    if not detected_color:
        return setting_color

    try:
        if isinstance(detected_color, str):
            detected_color = QColor(detected_color)
        else:
            detected_color = QColor(*detected_color)
        if not detected_color.isValid():
            return setting_color

        return detected_color

    except Exception:
        pass

    return setting_color

def _resolve_block_crop_bounds(
    img: np.ndarray,
    blk: TextBlock,
    default_padding: int,
) -> tuple[int, int, int, int]:
    from modules.utils.textblock import adjust_text_line_coordinates

    cx1, cy1, cx2, cy2 = adjust_text_line_coordinates(blk.xyxy, 10, 10, img)
    bubble_xyxy = getattr(blk, "bubble_xyxy", None)
    if getattr(blk, "text_class", None) != "text_bubble" or bubble_xyxy is None or len(bubble_xyxy) < 4:
        return cx1, cy1, cx2, cy2

    bx1, by1, bx2, by2 = [int(v) for v in bubble_xyxy[:4]]
    bubble_margin = max(4, min(default_padding + 3, 12))
    bubble_inset_y = max(2, min(default_padding + 1, 8))

    cx1 = min(cx1, max(0, bx1 - bubble_margin))
    cy1 = min(cy1, max(0, by1 + bubble_inset_y))
    cx2 = max(cx2, min(img.shape[1], bx2 + bubble_margin))
    cy2 = max(cy2, min(img.shape[0], by2 - bubble_inset_y))
    return cx1, cy1, cx2, cy2


def _select_text_like_components(
    crop_mask: np.ndarray,
    text_bounds: tuple[int, int, int, int],
    *,
    search_padding: int,
    core_padding: int = 2,
) -> np.ndarray:
    """Keep text-connected components while rejecting sparse bubble outlines."""
    binary = crop_mask > 0
    num_labels, labels, stats, _centroids = imk.connected_components_with_stats(
        binary,
        connectivity=4,
        compute_centroids=False,
    )
    if num_labels <= 1:
        return np.zeros(crop_mask.shape[:2], dtype=np.uint8)

    height, width = crop_mask.shape[:2]
    tx1, ty1, tx2, ty2 = [int(v) for v in text_bounds]
    search_region = np.zeros((height, width), dtype=bool)
    sx1 = max(0, tx1 - search_padding)
    sy1 = max(0, ty1 - search_padding)
    sx2 = min(width, tx2 + search_padding)
    sy2 = min(height, ty2 + search_padding)
    if sx2 <= sx1 or sy2 <= sy1:
        return np.zeros(crop_mask.shape[:2], dtype=np.uint8)
    search_region[sy1:sy2, sx1:sx2] = True

    candidate_labels = np.unique(labels[search_region])
    candidate_labels = candidate_labels[candidate_labels > 0]
    if candidate_labels.size == 0:
        return np.zeros(crop_mask.shape[:2], dtype=np.uint8)

    core_region = np.zeros((height, width), dtype=bool)
    cx1 = max(0, tx1 - core_padding)
    cy1 = max(0, ty1 - core_padding)
    cx2 = min(width, tx2 + core_padding)
    cy2 = min(height, ty2 + core_padding)
    core_region[cy1:cy2, cx1:cx2] = True
    core_counts = np.bincount(labels[core_region].ravel(), minlength=num_labels)

    text_width = max(1, tx2 - tx1)
    text_height = max(1, ty2 - ty1)
    outline_length_threshold = max(24, int(round(0.30 * max(text_width, text_height))))

    def is_probable_outline(label: int) -> bool:
        component_width = int(stats[label, imk.CC_STAT_WIDTH])
        component_height = int(stats[label, imk.CC_STAT_HEIGHT])
        component_area = int(stats[label, imk.CC_STAT_AREA])
        bbox_area = max(1, component_width * component_height)
        density = component_area / float(bbox_area)
        return density < 0.08 and max(component_width, component_height) > outline_length_threshold

    anchor_labels = []
    for label_value in candidate_labels:
        label = int(label_value)
        area = max(1, int(stats[label, imk.CC_STAT_AREA]))
        core_coverage = int(core_counts[label]) / float(area)
        if core_coverage >= 0.20 and not is_probable_outline(label):
            anchor_labels.append(label)

    if not anchor_labels:
        return np.zeros(crop_mask.shape[:2], dtype=np.uint8)

    keep_labels = set(anchor_labels)
    for label_value in candidate_labels:
        label = int(label_value)
        if label in keep_labels or is_probable_outline(label):
            continue

        x = int(stats[label, imk.CC_STAT_LEFT])
        y = int(stats[label, imk.CC_STAT_TOP])
        component_width = int(stats[label, imk.CC_STAT_WIDTH])
        component_height = int(stats[label, imk.CC_STAT_HEIGHT])
        area = max(1, int(stats[label, imk.CC_STAT_AREA]))
        x2 = x + component_width
        y2 = y + component_height

        for anchor in anchor_labels:
            anchor_x = int(stats[anchor, imk.CC_STAT_LEFT])
            anchor_y = int(stats[anchor, imk.CC_STAT_TOP])
            anchor_width = int(stats[anchor, imk.CC_STAT_WIDTH])
            anchor_height = int(stats[anchor, imk.CC_STAT_HEIGHT])
            anchor_area = max(1, int(stats[anchor, imk.CC_STAT_AREA]))
            anchor_x2 = anchor_x + anchor_width
            anchor_y2 = anchor_y + anchor_height

            area_similarity = min(area, anchor_area) / float(max(area, anchor_area))
            height_similarity = min(component_height, anchor_height) / float(max(component_height, anchor_height))
            width_similarity = min(component_width, anchor_width) / float(max(component_width, anchor_width))
            row_overlap = max(0, min(y2, anchor_y2) - max(y, anchor_y))
            column_overlap = max(0, min(x2, anchor_x2) - max(x, anchor_x))
            horizontal_gap = max(0, max(x, anchor_x) - min(x2, anchor_x2))
            vertical_gap = max(0, max(y, anchor_y) - min(y2, anchor_y2))

            same_row = (
                row_overlap >= 0.50 * min(component_height, anchor_height)
                and height_similarity >= 0.45
                and horizontal_gap <= max(18, int(round(0.80 * max(component_height, anchor_height))))
            )
            same_column = (
                column_overlap >= 0.50 * min(component_width, anchor_width)
                and width_similarity >= 0.45
                and vertical_gap <= max(18, int(round(0.80 * max(component_width, anchor_width))))
            )
            if area_similarity >= 0.18 and (same_row or same_column):
                keep_labels.add(label)
                break

    return np.where(labels_in(labels, list(keep_labels), num_labels), 255, 0).astype(np.uint8)

def build_block_mask_data(
    img: np.ndarray,
    blk: TextBlock,
    default_padding: int = 5,
    require_text_or_translation: bool = True,
    clip_to_bubble: bool = False,
) -> tuple[np.ndarray | None, tuple[int, int, int, int] | None]:
    from modules.detection.utils.content import detect_content_mask_in_bbox

    if require_text_or_translation and not blk.text and not blk.translation:
        return None, None

    cx1, cy1, cx2, cy2 = _resolve_block_crop_bounds(img, blk, default_padding)
    crop = img[cy1:cy2, cx1:cx2]

    crop_mask = detect_content_mask_in_bbox(crop)
    if crop_mask is None or not np.any(crop_mask):
        return None, None

    close_kernel = imk.get_structuring_element(imk.MORPH_RECT, (3, 3))
    crop_mask = imk.morphology_ex(crop_mask, imk.MORPH_CLOSE, close_kernel)

    if clip_to_bubble and getattr(blk, "text_class", None) == "text_bubble" and getattr(blk, "bubble_xyxy", None) is not None:
        # Start from components anchored in the detector box. Nearby components
        # are admitted only when their size and row/column alignment match an
        # anchored glyph; sparse, long components are bubble outlines.
        tx1, ty1, tx2, ty2 = [int(round(float(v))) for v in blk.xyxy[:4]]
        text_bounds = (tx1 - cx1, ty1 - cy1, tx2 - cx1, ty2 - cy1)
        search_padding = max(16, min(default_padding + 23, 32))
        crop_mask = _select_text_like_components(
            crop_mask,
            text_bounds,
            search_padding=search_padding,
        )
    kernel_size = default_padding
    dilate_iterations = 3

    if clip_to_bubble and getattr(blk, "text_class", None) == "text_bubble" and getattr(blk, "bubble_xyxy", None) is not None:
        inset = max(1, kernel_size)
        dilated_crop_mask = clip_mask_components_to_bubble(
            crop_mask,
            (cx1, cy1, cx2, cy2),
            blk.bubble_xyxy,
            inset=inset,
            image=img,
            seed_bbox=blk.xyxy,
            dilate_kernel_size=kernel_size,
            dilate_iterations=dilate_iterations,
        )
    else:
        dil_kernel = np.ones((kernel_size, kernel_size), np.uint8)
        dilated_crop_mask = imk.dilate(crop_mask, dil_kernel, iterations=dilate_iterations)

    if clip_to_bubble and getattr(blk, "text_class", None) == "text_bubble" and getattr(blk, "bubble_xyxy", None) is not None:
        # The generated stroke is dilated again when rasterized. Retain the
        # detector envelope plus a narrow halo around any glyph-like neighbour
        # admitted above; rejected outline components cannot widen this region.
        final_padding = 2
        tx1, ty1, tx2, ty2 = [int(round(float(v))) for v in blk.xyxy[:4]]
        ex1 = max(0, tx1 - cx1 - final_padding)
        ey1 = max(0, ty1 - cy1 - final_padding)
        ex2 = min(dilated_crop_mask.shape[1], tx2 - cx1 + final_padding)
        ey2 = min(dilated_crop_mask.shape[0], ty2 - cy1 + final_padding)
        text_envelope = np.zeros(dilated_crop_mask.shape, dtype=bool)
        if ex2 > ex1 and ey2 > ey1:
            text_envelope[ey1:ey2, ex1:ex2] = True

        component_halo = imk.dilate(
            (crop_mask > 0).astype(np.uint8),
            np.ones((5, 5), np.uint8),
            iterations=1,
        ) > 0
        text_envelope |= component_halo
        dilated_crop_mask = np.where(text_envelope, dilated_crop_mask, 0).astype(np.uint8)
    return dilated_crop_mask, (cx1, cy1, cx2, cy2)



def collect_block_mask_data(
    img: np.ndarray,
    blk_list: list[TextBlock],
    default_padding: int = 5,
    require_text_or_translation: bool = True,
    clip_to_bubble: bool = True,
    prepared_masks: PreparedBlockMasks | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for blk in blk_list:
        crop_mask, bounds = build_block_mask_data(
            img,
            blk,
            default_padding=default_padding,
            require_text_or_translation=require_text_or_translation,
            clip_to_bubble=clip_to_bubble,
        )
        if prepared_masks is not None and clip_to_bubble and (not require_text_or_translation or blk.text or blk.translation):
            prepared_masks.store(img, blk, default_padding, crop_mask, bounds)
        if crop_mask is None or bounds is None:
            continue
        entries.append({"block": blk, "mask": crop_mask, "bounds": bounds})
    return entries


def generate_mask(img: np.ndarray, blk_list: list[TextBlock], default_padding: int = 5, *, prepared_masks: PreparedBlockMasks | None = None) -> np.ndarray:
    """
    Generate a text-removal mask from filtered connected components and
    only lightly expand it to catch antialiasing around glyph edges.
    """
    h, w, _ = img.shape
    mask = np.zeros((h, w), dtype=np.uint8)

    for entry in collect_block_mask_data(img, blk_list, default_padding=default_padding, prepared_masks=prepared_masks):
        cx1, cy1, cx2, cy2 = entry["bounds"]
        crop_mask = entry["mask"]
        mask[cy1:cy2, cx1:cx2] = np.bitwise_or(mask[cy1:cy2, cx1:cx2], crop_mask)

    return mask
