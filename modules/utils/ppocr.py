"""Shared Kellenok PP-OCR preprocessing for RGB comic images.

Recipe: https://huggingface.co/Kellenok/PP-OCRv6_manga
The models receive BGR tensors. The Kellenok resize/crop recipe is implemented
with imkit; Pillow bilinear interpolation can differ from OpenCV numerically.
"""
from __future__ import annotations

import math
import imkit as imk
from PIL import Image
import numpy as np
import onnxruntime as ort
import pyclipper

LINE_DETECTOR_ID = "comic-ppocr-v0.2-imkit-1"


def session_options(threads: int = 4) -> ort.SessionOptions:
    options = ort.SessionOptions()
    options.log_severity_level = 3
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.enable_cpu_mem_arena = True
    options.enable_mem_pattern = True
    # Detection and recognition own separate sessions; idle pools should not spin.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return options


def detector_size(height: int, width: int) -> tuple[int, int]:
    if min(height, width) <= 0:
        raise ValueError("Cannot detect lines in an empty image")
    if max(height, width) / min(height, width) > 2:
        ratio = min(1.0, math.sqrt(0.75 * 960**2 / (height * width)))
    else:
        ratio = min(1.0, 960 / max(height, width))
    resized_width = max(32, round(width * ratio / 32) * 32)
    resized_height = max(32, round(height * ratio / 32) * 32)
    return resized_height, resized_width


def detector_input(image: np.ndarray) -> np.ndarray:
    resized_height, resized_width = detector_size(*image.shape[:2])
    rgb = imk.resize(image[:, :, :3], (resized_width, resized_height), mode=Image.Resampling.BILINEAR)
    data = np.ascontiguousarray(rgb.transpose(2, 0, 1)[::-1], dtype=np.float32)
    data /= np.float32(255.0)
    data -= np.array([0.485, 0.456, 0.406], np.float32)[:, None, None]
    data /= np.array([0.229, 0.224, 0.225], np.float32)[:, None, None]
    return data[None]


def detector_quads(prediction: np.ndarray, height: int, width: int) -> list[np.ndarray]:
    probability = np.asarray(prediction)[0, 0]
    map_height, map_width = probability.shape
    contours, _ = imk.find_contours((probability > 0.15).astype(np.uint8) * 255, threshold=127)
    quads = []
    for contour in contours[:1000]:
        points = contour.reshape(-1, 2)
        # imkit traces every border pixel. Drop straight-run interior points,
        # equivalent to the simple chain representation used by the recipe.
        if len(points) > 2:
            directions = np.sign(np.roll(points, -1, axis=0) - points)
            points = points[np.any(directions != np.roll(directions, 1, axis=0), axis=1)]
        if len(points) < 4:
            continue
        x1, y1 = points.min(axis=0)
        x2, y2 = points.max(axis=0)
        mask = np.zeros((y2 - y1 + 1, x2 - x1 + 1), np.uint8)
        mask = imk.fill_poly(mask, points - np.array([x1, y1]), color=1)
        if imk.mean(probability[y1:y2 + 1, x1:x2 + 1], mask)[0] < 0.25:
            continue
        area, perimeter = imk.contour_area(points), imk.arc_length(points, closed=True)
        if min(area, perimeter) <= 0:
            continue
        offset = pyclipper.PyclipperOffset()
        offset.AddPath(points.tolist(), pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
        expanded = offset.Execute(area * 1.4 / perimeter)
        if len(expanded) != 1:
            continue
        rectangle = imk.min_area_rect(np.asarray(expanded[0], np.float32))
        if min(rectangle[1]) < 3:
            continue
        quad = imk.box_points(rectangle)
        quad[:, 0] = np.clip(np.round(quad[:, 0] / map_width * width), 0, width)
        quad[:, 1] = np.clip(np.round(quad[:, 1] / map_height * height), 0, height)
        quads.append(quad.astype(np.int32))
    return quads


def line_axis_box(line) -> tuple[int, int, int, int] | None:
    array = np.asarray(line)
    if not np.isfinite(array).all():
        return None
    if array.ndim == 2 and array.shape[1] == 2 and len(array) >= 4:
        return int(array[:, 0].min()), int(array[:, 1].min()), int(array[:, 0].max()), int(array[:, 1].max())
    if array.size == 4:
        return tuple(int(round(float(v))) for v in array.reshape(-1))
    return None


def line_crop(image: np.ndarray, line) -> np.ndarray | None:
    box = line_axis_box(line)
    if box is None:
        return None
    x1, y1, x2, y2 = box
    if x2 <= x1 or y2 <= y1:
        return None
    margin = max(2, round(min(x2 - x1, y2 - y1) * 0.15))
    height, width = image.shape[:2]
    left, top = max(0, min(width, x1 - margin)), max(0, min(height, y1 - margin))
    right, bottom = max(0, min(width, x2 + margin)), max(0, min(height, y2 + margin))
    if right <= left or bottom <= top:
        return None
    crop = image[top:bottom, left:right, :3]
    if crop.size == 0:
        return None
    if y2 - y1 > x2 - x1:
        crop = np.rot90(crop)
    return np.ascontiguousarray(crop)


def recognition_width(image: np.ndarray) -> int:
    height, width = image.shape[:2]
    natural_width = round(48 * width / max(1, height))
    return max(16, min(2400 if natural_width > 2000 else 640, natural_width))


def recognition_input(image: np.ndarray) -> np.ndarray:
    resized = imk.resize(image[:, :, :3], (recognition_width(image), 48), mode=Image.Resampling.BILINEAR)
    data = np.ascontiguousarray(resized.transpose(2, 0, 1)[::-1], dtype=np.float32)
    data /= np.float32(127.5)
    data -= np.float32(1.0)
    return data
