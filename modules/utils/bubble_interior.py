"""Recover a closed bubble interior without selecting a particular fill colour."""

import numpy as np
import imkit as imk


def refine_closed_bubble_interior(crop: np.ndarray, approximate: np.ndarray) -> np.ndarray:
    """Use an enclosing ink outline when available; keep the original mask otherwise.

    Hole filling includes text and artwork within the contour. Background tones
    are not filtered by colour, so the uniformity check can still reject artwork.
    """
    approximate = approximate > 0
    reference_area = int(np.count_nonzero(approximate))
    if reference_area < 64:
        return approximate
    rgb = crop[..., :3].astype(np.float32)
    ink = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32) < 80
    ink = imk.morphology_ex(ink, imk.MORPH_CLOSE, np.ones((3, 3), np.uint8)) > 0
    enclosed = imk.close_holes(ink) & ~ink
    _count, labels = imk.connected_components(enclosed, connectivity=8)
    areas = np.bincount(labels.ravel())
    overlaps = np.bincount(labels[approximate].ravel(), minlength=len(areas))
    eligible = (areas >= 64) & (overlaps >= areas * 0.60)
    eligible[0] = False
    if not np.any(eligible):
        return approximate
    largest = int(np.max(areas[eligible]))
    # Multiple large cavities can indicate artwork dividing the bubble or
    # overlapping bubbles. Keep the broader sample in that ambiguous case.
    if np.count_nonzero(eligible & (areas >= largest * 0.10)) > 1:
        return approximate
    # Small letter counters and nearby paper pockets are not bubble contours.
    eligible &= areas >= max(64, int(largest * 0.01))
    cavities = eligible[labels]
    if np.count_nonzero(cavities) < reference_area * 0.35:
        return approximate
    # Rejoin narrow ink bridges before filling holes, retaining interior strokes
    # and artwork in the footprint rather than excluding them from the sample.
    interior = imk.close_holes(
        imk.morphology_ex(cavities, imk.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    )
    interior = imk.erode(interior, np.ones((3, 3), np.uint8), iterations=3) > 0
    return interior if np.count_nonzero(interior) >= 64 else approximate
