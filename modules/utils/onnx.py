from __future__ import annotations

from typing import Any, Optional
import onnxruntime as ort


def make_session_options(
    *, 
    log_severity_level: int = 3,
    low_mem: bool = False,
) -> Any:
    """Create ONNXRuntime SessionOptions with optional low-memory toggles."""

    so = ort.SessionOptions()
    try:
        so.log_severity_level = int(log_severity_level)
    except Exception:
        pass

    # Default to low-memory mode (reduces peak RSS for large batches).
    if low_mem:
        # These options trade memory for speed; useful for huge batches.
        try:
            so.enable_mem_pattern = False
        except Exception:
            pass
        try:
            so.enable_cpu_mem_arena = False
        except Exception:
            pass

    return so


def make_session(
    model_path: str,
    *,
    providers: list[Any],
    sess_options: Optional[Any] = None,
) -> Any:
    """Create an ONNXRuntime InferenceSession honoring CT_ORT_* toggles."""
    so = sess_options if sess_options is not None else make_session_options()
    # Separate detector/OCR/inpainting pools otherwise busy-wait while NumPy
    # and Mahotas process the image. Let CPU-only idle workers sleep without
    # changing thread counts or overriding an explicit caller setting.
    cpu_only = bool(providers) and all(
        (provider[0] if isinstance(provider, tuple) else provider) == "CPUExecutionProvider"
        for provider in providers
    )
    if cpu_only:
        for key in ("session.intra_op.allow_spinning", "session.inter_op.allow_spinning"):
            try:
                so.get_session_config_entry(key)
            except RuntimeError:
                so.add_session_config_entry(key, "0")
    return ort.InferenceSession(model_path, sess_options=so, providers=providers)
