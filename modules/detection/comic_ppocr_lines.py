"""Comic PP-OCR line detection inside RT-DETR blocks, for all scripts."""
from __future__ import annotations

import numpy as np

from modules.utils.device import get_providers
from modules.utils.download import ModelDownloader, ModelID
from modules.utils.onnx import make_session
from modules.utils.ppocr import LINE_DETECTOR_ID, detector_input, detector_size, detector_quads, line_axis_box, session_options
from modules.utils.textblock import TextBlock

CONTEXT_PX = 24


def infer_direction(lines, box, source_language: str = "") -> str:
    horizontal = vertical = 0.0
    boxes = [line_axis_box(line) for line in lines]
    boxes = [b for b in boxes if b is not None]
    for x1, y1, x2, y2 in boxes:
        width, height = max(1, x2 - x1), max(1, y2 - y1)
        horizontal += max(0, width / height - 1)
        vertical += max(0, height / width - 1)
    if vertical > horizontal * 1.15 + 0.2:
        return "vertical"
    if horizontal > vertical * 1.15 + 0.2:
        return "horizontal"
    if boxes:
        box = [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]
    x1, y1, x2, y2 = box
    if y2 - y1 > (x2 - x1) * 1.25:
        return "vertical"
    if x2 - x1 > (y2 - y1) * 1.25:
        return "horizontal"
    return "vertical" if source_language in {"Japanese", "ja"} else "horizontal"


def sort_lines(lines, direction: str):
    return sorted(lines, key=lambda q: (-line_axis_box(q)[0], line_axis_box(q)[1]) if direction == "vertical" else (line_axis_box(q)[1], line_axis_box(q)[0]))


class ComicPpocrLineDetector:
    def __init__(self, device: str = "cpu"):
        self.device = device
        self.session = None

    def initialize(self) -> None:
        if self.session is None:
            path = ModelDownloader.primary_path(ModelID.COMIC_PPOCR_DET)
            self.session = make_session(path, providers=get_providers(self.device), sess_options=session_options())

    def detect_lines(self, image: np.ndarray) -> list[np.ndarray]:
        self.initialize()
        prediction = self.session.run([self.session.get_outputs()[0].name], {self.session.get_inputs()[0].name: detector_input(image)})[0]
        return detector_quads(prediction, image.shape[0], image.shape[1])

    def annotate(self, image: np.ndarray, blocks: list[TextBlock], source_language: str | None = None) -> list[TextBlock]:
        height, width = image.shape[:2]
        groups = {}
        for block in blocks:
            bx1, by1, bx2, by2 = (float(v) for v in block.xyxy[:4])
            x1, y1 = max(0, int(np.floor(bx1)) - CONTEXT_PX), max(0, int(np.floor(by1)) - CONTEXT_PX)
            x2, y2 = min(width, int(np.ceil(bx2)) + CONTEXT_PX), min(height, int(np.ceil(by2)) + CONTEXT_PX)
            if x2 <= x1 or y2 <= y1:
                block.lines = []
                block.line_detector = LINE_DETECTOR_ID
                continue
            size = detector_size(y2 - y1, x2 - x1)
            groups.setdefault(size, []).append((block, (bx1, by1, bx2, by2), (x1, y1, x2, y2)))
        if not groups:
            return []
        self.initialize()
        input_name = self.session.get_inputs()[0].name
        output_name = self.session.get_outputs()[0].name
        for (input_height, input_width), jobs in groups.items():
            # Match the PWA's same-shape scheduling without padding or retaining
            # a whole page of prepared tensors. Keep each batch under 32 MiB.
            batch_size = max(1, min(4, (32 * 1024 * 1024) // (3 * input_height * input_width * 4)))
            for start in range(0, len(jobs), batch_size):
                batch = jobs[start:start + batch_size]
                data = np.empty((len(batch), 3, input_height, input_width), dtype=np.float32)
                for index, (_block, _box, (x1, y1, x2, y2)) in enumerate(batch):
                    data[index] = detector_input(image[y1:y2, x1:x2])[0]
                prediction = self.session.run([output_name], {input_name: data})[0]
                for index, (block, (bx1, by1, bx2, by2), (x1, y1, x2, y2)) in enumerate(batch):
                    lines = [quad + np.array([x1, y1]) for quad in detector_quads(prediction[index:index + 1], y2 - y1, x2 - x1)]
                    lines = [quad.tolist() for quad in lines if bx1 <= quad[:, 0].mean() <= bx2 and by1 <= quad[:, 1].mean() <= by2]
                    block.direction = infer_direction(lines, block.xyxy, source_language or getattr(block, "source_lang", ""))
                    block.lines = sort_lines(lines, block.direction)
                    block.line_detector = LINE_DETECTOR_ID
        # Empty DB detections must not turn into whole-block OCR hallucinations.
        return [block for block in blocks if block.lines]


_DETECTORS: dict[str, ComicPpocrLineDetector] = {}


def annotate_blocks_with_comic_ppocr_lines(image: np.ndarray, blocks: list[TextBlock], source_language: str | None = None, device: str = "cpu") -> list[TextBlock]:
    if image is None or image.size == 0 or not blocks:
        return blocks
    if device not in _DETECTORS:
        _DETECTORS[device] = ComicPpocrLineDetector(device)
    return _DETECTORS[device].annotate(image, blocks, source_language)
