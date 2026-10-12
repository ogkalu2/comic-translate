"""Source-image bubble segmentation before inset and target-bound mapping."""
from dataclasses import dataclass
import numpy as np
import imkit as imk
from imkit.components import labels_in


@dataclass(frozen=True)
class BubbleSegmentation:
    mask: np.ndarray | None
    bounds: tuple[int, int, int, int] | None = None
    seed: tuple[int, int, int, int] | None = None


def segment_bubble(image, bubble_xyxy, seed_bbox=None):
    """Keep the existing seed histogram, connectivity and leakage decision."""
    try:
        bx1, by1, bx2, by2 = [int(v) for v in bubble_xyxy[:4]]
        height, width = image.shape[:2]
        cy1, cy2 = max(0, by1 - 5), min(height, by2 + 5)
        cx1, cx2 = max(0, bx1 - 5), min(width, bx2 + 5)
        crop = image[cy1:cy2, cx1:cx2]
        if crop.ndim == 3:
            gray = (0.299 * crop[..., 2] + 0.587 * crop[..., 1] + 0.114 * crop[..., 0]).astype(np.uint8)
        else:
            gray = crop.copy()
        if seed_bbox is not None:
            sx1, sy1, sx2, sy2 = [int(v) for v in seed_bbox[:4]]
        else:
            sx1, sx2 = (bx1 + bx2) // 2 - 5, (bx1 + bx2) // 2 + 5
            sy1, sy2 = (by1 + by2) // 2 - 5, (by1 + by2) // 2 + 5
        sy1r, sy2r = max(0, sy1 - cy1), min(cy2 - cy1, sy2 - cy1)
        sx1r, sx2r = max(0, sx1 - cx1), min(cx2 - cx1, sx2 - cx1)
        seed_region = gray[sy1r:sy2r, sx1r:sx2r]
        if seed_region.size == 0:
            return BubbleSegmentation(None)
        hist, edges = np.histogram(seed_region, bins=16, range=(0, 256))
        index = np.argmax(hist)
        bg_value = (edges[index] + edges[index + 1]) / 2.0
        background = np.abs(gray - bg_value) <= 20
        count, labels = imk.connected_components(background, connectivity=4)
        seed_pixels = background[sy1r:sy2r, sx1r:sx2r]
        selected = np.unique(labels[sy1r:sy2r, sx1r:sx2r][seed_pixels])
        selected = selected[selected > 0]
        if selected.size == 0:
            return BubbleSegmentation(None)
        mask = labels_in(labels, selected, count)
        by1r, by2r = by1 - cy1, by2 - cy1
        bx1r, bx2r = bx1 - cx1, bx2 - cx1
        border = []
        if 0 <= by1r < mask.shape[0]:
            border.extend(mask[by1r, max(0, bx1r):min(mask.shape[1], bx2r)])
        if 0 <= by2r - 1 < mask.shape[0]:
            border.extend(mask[by2r - 1, max(0, bx1r):min(mask.shape[1], bx2r)])
        if 0 <= bx1r < mask.shape[1]:
            border.extend(mask[max(0, by1r):min(mask.shape[0], by2r), bx1r])
        if 0 <= bx2r - 1 < mask.shape[1]:
            border.extend(mask[max(0, by1r):min(mask.shape[0], by2r), bx2r - 1])
        border = np.array(border)
        touch_ratio = np.mean(border) if border.size else 0.0
        if not touch_ratio < 0.5:
            return BubbleSegmentation(None)
        mask = imk.close_holes(mask)
        mask.flags.writeable = False
        return BubbleSegmentation(mask, (cx1, cy1, cx2, cy2), (sx1, sy1, sx2, sy2))
    except Exception:
        return BubbleSegmentation(None)
