from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import logging

logger = logging.getLogger(__name__)


class ParallelInpainting:
    """Prepare cleanup during translation, publishing only the final block selection."""

    def __init__(self, blocks, clean):
        self._block_ids = tuple(id(block) for block in blocks)
        self._blocks = deepcopy(blocks)
        self._clean = clean

    def __enter__(self):
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="page-inpaint")
        try:
            self._future = self._executor.submit(self._clean, self._blocks)
        except BaseException:
            self._executor.shutdown(wait=True)
            raise
        return self

    def __exit__(self, *exc):
        # Never let work leak into another page after translation failure/cancellation.
        self._executor.shutdown(wait=True)

    def finish(self, blocks):
        if tuple(id(block) for block in blocks) == self._block_ids:
            return self._future.result()
        # Recompute from the original image when any translation was omitted.
        # The speculative error/result does not belong to this different selection.
        logger.info("Parallel inpaint: final selection changed; rebuilding cleanup")
        return self._clean(deepcopy(blocks))
