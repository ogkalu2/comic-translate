from __future__ import annotations

from typing import Any, List, Tuple, Optional
import numpy as np

from modules.ocr.base import OCREngine
from modules.utils.textblock import TextBlock
from modules.utils.textblock import lists_to_blk_list
from modules.utils.language_utils import is_no_space_lang, normalize_script
from modules.utils.device import get_providers
from modules.utils.download import ModelDownloader, ModelID
from modules.utils.onnx import make_session
from modules.utils.ppocr import (
	LINE_DETECTOR_ID, detector_input, detector_quads, line_crop,
	recognition_input, session_options,
)
from modules.detection.comic_ppocr_lines import (
	annotate_blocks_with_comic_ppocr_lines, infer_direction, sort_lines,
)
from .preprocessing import crop_quad
from .postprocessing import CTCLabelDecoder


LANG_TO_REC_MODEL: dict[str, ModelID] = {
	'ch': ModelID.PPOCR_V6_REC_SMALL,
	'ja': ModelID.MANGA_PPOCR_REC,
	'fallback': ModelID.PPOCR_V6_REC_SMALL,
	'en': ModelID.PPOCR_V5_REC_EN_MOBILE,
	'ko': ModelID.PPOCR_V5_REC_KOREAN_MOBILE,
	'latin': ModelID.PPOCR_V5_REC_LATIN_MOBILE,
	'ru': ModelID.PPOCR_V5_REC_ESLAV_MOBILE,
	'eslav': ModelID.PPOCR_V5_REC_ESLAV_MOBILE,
}

JA_SMALL_LINE_THICKNESS_RATIO = 0.7
JA_SMALL_LINE_AREA_RATIO = 0.75


def _make_ppocr_session_options(threads: int = 4):
	return session_options(threads)


class PPOCRv5Engine(OCREngine):
	"""PP-OCR ONNX recognition with the Kellenok comic line recipe."""

	def __init__(self):
		# Sessions are created lazily in initialize(); keep startup light.
		self.det_sess: Optional[Any] = None
		self.rec_sess: Optional[Any] = None
		self.use_text_lines = True
		self.det_model = 'mobile'
		self.device = 'cpu'
		self.lang = 'ch'
		self.decoder: Optional[CTCLabelDecoder] = None
		self.rec_img_shape = (3, 48, 320)
		self.rec_batch_size = 16
		self.rec_threads = 4

	def initialize(
		self, 
		lang: str = 'ch', 
		device: str = 'cpu', 
		det_model: str = 'mobile',
		use_text_lines: bool = True
	) -> None:
		self.det_model = det_model
		self.device = device
		self.lang = lang
		self.use_text_lines = use_text_lines
		self.rec_batch_size = 16
		self.rec_threads = 4
		rec_id = LANG_TO_REC_MODEL.get(lang, ModelID.PPOCR_V6_REC_SMALL)
		ModelDownloader.ensure([rec_id])

		rec_paths = ModelDownloader.file_path_map(rec_id)
		rec_model = [p for n, p in rec_paths.items() if n.endswith('.onnx')][0]
		# dict file name can vary per lang
		dict_file = [p for n, p in rec_paths.items() if n.endswith('.txt')]
		dict_path = dict_file[0] if dict_file else None

		providers = get_providers(device)
		sess_opt = _make_ppocr_session_options(self.rec_threads)
		self.rec_sess = make_session(rec_model, sess_options=sess_opt, providers=providers)

		# Prepare CTC decoder
		if dict_path:
			self.decoder = CTCLabelDecoder(dict_path=dict_path)
		else:
			# try pull embedded vocab from model metadata
			meta = self.rec_sess.get_modelmeta().custom_metadata_map
			if 'character' in meta:
				chars = meta['character'].splitlines()
				self.decoder = CTCLabelDecoder(charset=chars)
			else:
				raise RuntimeError('Recognition dictionary not found')

	def _det_infer(self, img: np.ndarray) -> Tuple[np.ndarray, List[float]]:
		self._ensure_det_session()
		assert self.det_sess is not None
		inp = detector_input(img)
		input_name = self.det_sess.get_inputs()[0].name
		output_name = self.det_sess.get_outputs()[0].name
		pred = self.det_sess.run([output_name], {input_name: inp})[0]
		quads = detector_quads(pred, img.shape[0], img.shape[1])
		boxes = np.asarray(quads, dtype=np.int32).reshape(-1, 4, 2)
		return boxes, [1.0] * len(boxes)

	def _ensure_det_session(self) -> None:
		if self.det_sess is not None:
			return
		det_id = ModelID.COMIC_PPOCR_DET
		ModelDownloader.ensure([det_id])
		det_path = ModelDownloader.primary_path(det_id)
		providers = get_providers(self.device)
		sess_opt = session_options()
		self.det_sess = make_session(det_path, sess_options=sess_opt, providers=providers)

	def _rec_infer(self, crops: List[np.ndarray]) -> Tuple[List[str], List[float]]:
		assert self.rec_sess is not None and self.decoder is not None
		if not crops:
			return [], []
		# Natural-width BGR tensors; batch equal widths across the whole page.
		prepared = [recognition_input(crop) for crop in crops]
		texts = [""] * len(crops)
		confs = [0.0] * len(crops)
		buckets: dict[int, list[int]] = {}
		for crop_index, tensor in enumerate(prepared):
			buckets.setdefault(tensor.shape[-1], []).append(crop_index)
		inp_name = self.rec_sess.get_inputs()[0].name
		out_name = self.rec_sess.get_outputs()[0].name
		for target_w, idxs in buckets.items():
			classes = len(self.decoder.dict_chars) + 2
			logits_bytes = max(1, (target_w + 3) // 4) * classes * 4
			batch_size = max(1, min(self.rec_batch_size, (32 * 1024 * 1024) // logits_bytes))
			for start in range(0, len(idxs), batch_size):
				batch_indices = idxs[start:start + batch_size]
				x = np.stack([prepared[index] for index in batch_indices])
				logits = self.rec_sess.run([out_name], {inp_name: x})[0]
				class_counts = {classes, classes - 1, classes - 2}
				if logits.ndim == 3 and logits.shape[-1] not in class_counts and logits.shape[1] in class_counts:
					logits = np.transpose(logits, (0, 2, 1))
				# Greedy CTC without dropping low-confidence characters.
				dec_texts, dec_confs = self.decoder(logits, prob_threshold=0.0)
				for oi, text, confidence in zip(batch_indices, dec_texts, dec_confs):
					texts[oi] = text
					confs[oi] = float(confidence)
		return texts, confs

	def process_image(self, img: np.ndarray, blk_list: List[TextBlock]) -> List[TextBlock]:
		if self.rec_sess is None or self.decoder is None:
			return blk_list
		if self.use_text_lines:
			# Saved/manual blocks may still carry heuristic lines. Fresh detections
			# retain their provenance through TextBlock.deep_copy and need no rerun.
			missing = [blk for blk in blk_list if getattr(blk, 'line_detector', '') != LINE_DETECTOR_ID]
			if missing:
				annotate_blocks_with_comic_ppocr_lines(img, missing, device=self.device)
			# Batch all blocks' line crops together so width-bucketing happens
			# across the whole page, not once per block (fewer ORT calls).
			block_crops: list[list[np.ndarray]] = []
			block_lines: list[list[Any]] = []
			all_crops: list[np.ndarray] = []
			for blk in blk_list:
				lines = getattr(blk, 'lines', None) or []
				if not getattr(blk, 'source_lang', ''):
					blk.source_lang = {'ch': 'zh', 'latin': 'en', 'eslav': 'ru', 'fallback': 'zh'}.get(self.lang, self.lang)
				blk.direction = infer_direction(lines, blk.xyxy, blk.source_lang)
				lines = sort_lines(lines, blk.direction)
				blk.lines = lines
				crops = [line_crop(img, line) for line in lines]
				valid_lines: list[Any] = []
				valid_crops: list[np.ndarray] = []
				for line, crop in zip(lines, crops):
					if crop is None or crop.size == 0:
						continue
					valid_lines.append(line)
					valid_crops.append(crop)
				crops = valid_crops
				block_crops.append(crops)
				block_lines.append(valid_lines)
				all_crops.extend(crops)

			all_texts, _ = self._rec_infer(all_crops)

			offset = 0
			for blk, lines, crops in zip(blk_list, block_lines, block_crops):
				texts = all_texts[offset:offset + len(crops)]
				offset += len(crops)
				texts = [text.strip() if text else "" for text in texts]
				blk.texts, blk.skipped_small_texts = _split_japanese_small_line_texts(blk, lines, texts)
				blk.text = ''.join(blk.texts) if is_no_space_lang(getattr(blk, 'source_lang', '')) else ' '.join(blk.texts)
			return blk_list
		boxes, _ = self._det_infer(img)
		if boxes is None or len(boxes) == 0:
			return blk_list
		# Keep boxes and crops paired: malformed detector quads are skipped rather
		# than aborting OCR for the entire page.
		valid_detections = [
			(quad, crop)
			for quad in boxes
			if (crop := line_crop(img, quad)) is not None and crop.size > 0
		]
		if not valid_detections:
			return blk_list
		valid_boxes, crops = zip(*valid_detections)
		texts, _ = self._rec_infer(crops)
		# map quads -> axis-aligned boxes
		bboxes = []
		for quad in valid_boxes:
			xs = quad[:, 0]
			ys = quad[:, 1]
			x1, y1, x2, y2 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
			bboxes.append((x1, y1, x2, y2))
		return lists_to_blk_list(blk_list, bboxes, texts)


def _should_rotate_line_crops(blk: TextBlock) -> bool:
	if (getattr(blk, 'direction', '') or '').strip().lower() != 'vertical':
		return False
	if getattr(blk, 'xyxy', None) is None:
		return False
	x1, y1, x2, y2 = [float(value) for value in blk.xyxy[:4]]
	width = max(1.0, x2 - x1)
	height = max(1.0, y2 - y1)
	# A square-ish block is usually one or two tall glyphs, not vertical text.
	return height > width * 1.15


def _crop_line(img: np.ndarray, line, rotate_vertical: bool = False) -> np.ndarray | None:
	arr = np.asarray(line)
	if arr.ndim == 2 and arr.shape[0] >= 4 and arr.shape[1] == 2:
		return crop_quad(img, arr.astype(np.float32))
	if arr.size != 4:
		return None
	x1, y1, x2, y2 = [int(round(float(v))) for v in arr.reshape(-1)[:4]]
	x1 = max(0, min(img.shape[1], x1))
	x2 = max(0, min(img.shape[1], x2))
	y1 = max(0, min(img.shape[0], y1))
	y2 = max(0, min(img.shape[0], y2))
	if x2 <= x1 or y2 <= y1:
		return None
	crop = img[y1:y2, x1:x2]
	h, w = crop.shape[:2]
	if rotate_vertical and h > 0 and w > 0:
		crop = np.rot90(crop)
	return crop


def _rec_target_width(img: np.ndarray, img_shape=(3, 48, 320)) -> int:
	_, H, W = img_shape
	h, w = img.shape[:2]
	ratio = w / float(max(1, h))
	return max(W, int(np.ceil(H * ratio)))


def _split_japanese_small_line_texts(
	blk: TextBlock,
	lines: List[Any],
	texts: List[str],
) -> tuple[list[str], list[dict[str, Any]]]:
	cleaned = [text.strip() for text in texts if text and text.strip()]
	if not _should_filter_japanese_small_lines(blk, texts):
		return cleaned, []
	if len(lines) < 2 or len(lines) != len(texts):
		return cleaned, []

	line_infos: list[dict[str, Any]] = []
	for index, (line, text) in enumerate(zip(lines, texts)):
		box = _line_axis_box(line)
		if box is None:
			continue
		x1, y1, x2, y2 = box
		width = max(1.0, float(x2 - x1))
		height = max(1.0, float(y2 - y1))
		line_infos.append(
			{
				"line_index": index,
				"line": line,
				"text": (text or "").strip(),
				"width": width,
				"height": height,
				"area": width * height,
			}
		)

	if len(line_infos) < 2:
		return cleaned, []

	direction = (getattr(blk, "direction", "") or "").strip().lower()
	use_width_as_thickness = direction == "vertical"
	median_thickness = float(
		np.median([info["width"] if use_width_as_thickness else info["height"] for info in line_infos])
	)
	median_area = float(np.median([info["area"] for info in line_infos]))
	kept_infos: list[dict[str, Any]] = []
	skipped_infos: list[dict[str, Any]] = []

	for info in line_infos:
		thickness = info["width"] if use_width_as_thickness else info["height"]
		thickness_ratio = thickness / max(1.0, median_thickness)
		area_ratio = info["area"] / max(1.0, median_area)
		info["thickness_ratio_to_block_median"] = thickness_ratio
		info["height_ratio_to_block_median"] = info["height"] / max(1.0, float(np.median([entry["height"] for entry in line_infos])))
		info["width_ratio_to_block_median"] = info["width"] / max(1.0, float(np.median([entry["width"] for entry in line_infos])))
		info["area_ratio_to_block_median"] = area_ratio
		is_small = (
			thickness_ratio < JA_SMALL_LINE_THICKNESS_RATIO
			and area_ratio < JA_SMALL_LINE_AREA_RATIO
		)
		if is_small:
			skipped_infos.append(info)
		else:
			kept_infos.append(info)

	if not kept_infos:
		return cleaned, []

	kept_texts = [info["text"] for info in kept_infos if info["text"]]
	skipped_texts = [info for info in skipped_infos if info["text"]]
	return kept_texts, skipped_texts


def _line_axis_box(line: Any) -> tuple[int, int, int, int] | None:
	arr = np.asarray(line)
	if arr.ndim == 2 and arr.shape[0] >= 4 and arr.shape[1] == 2:
		xs = arr[:, 0]
		ys = arr[:, 1]
		return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
	if arr.size != 4:
		return None
	x1, y1, x2, y2 = [int(round(float(v))) for v in arr.reshape(-1)[:4]]
	return x1, y1, x2, y2


def _is_japanese_source_lang(lang_code: str | None) -> bool:
	return (lang_code or "").strip().lower().startswith("ja")


def _should_filter_japanese_small_lines(blk: TextBlock, texts: List[str]) -> bool:
	if _is_japanese_source_lang(getattr(blk, "source_lang", "")):
		return True
	if normalize_script(getattr(blk, "script", "")) == "Japanese":
		return True
	return False

