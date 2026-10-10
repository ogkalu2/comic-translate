import threading
import unittest
from types import SimpleNamespace

from pipeline.parallel_inpainting import ParallelInpainting


class ParallelInpaintingTests(unittest.TestCase):
    def test_cleanup_overlaps_request_and_uses_copied_blocks(self):
        block = SimpleNamespace(text='source', translation='', bounds=[0, 1])
        started, translated = threading.Event(), threading.Event()

        def clean(blocks):
            started.set()
            if not translated.wait(2):
                raise AssertionError('cleanup and translation did not overlap')
            self.assertEqual(blocks[0].translation, '')
            blocks[0].bounds[0] = 99
            return 'cleaned'

        preparation = ParallelInpainting([block], clean)
        with preparation:
            self.assertTrue(started.wait(2))
            block.translation = 'translated'
            translated.set()
        self.assertEqual(preparation.finish([block]), 'cleaned')
        self.assertEqual(block.bounds, [0, 1])

    def test_omitted_translation_does_not_publish_speculative_cleanup(self):
        a, b = SimpleNamespace(text='a'), SimpleNamespace(text='b')
        calls = []

        def clean(blocks):
            calls.append([block.text for block in blocks])
            return tuple(block.text for block in blocks)

        preparation = ParallelInpainting([a, b], clean)
        with preparation:
            pass
        self.assertEqual(preparation.finish([a]), ('a',))
        self.assertEqual(calls, [['a', 'b'], ['a']])

    def test_empty_translation_selection_rebuilds_empty_cleanup(self):
        preparation = ParallelInpainting([SimpleNamespace(text='a')], lambda blocks: len(blocks))
        with preparation:
            pass
        self.assertEqual(preparation.finish([]), 0)

    def test_translation_error_is_preserved_and_worker_drained(self):
        started, finished = threading.Event(), threading.Event()

        def clean(blocks):
            started.set()
            finished.set()
            raise ValueError('speculative failure')

        with self.assertRaisesRegex(RuntimeError, 'translation failure'):
            with ParallelInpainting([], clean):
                self.assertTrue(started.wait(2))
                raise RuntimeError('translation failure')
        self.assertTrue(finished.is_set())
        self.assertFalse(any(t.name.startswith('page-inpaint') for t in threading.enumerate()))

    def test_cleanup_error_surfaces_only_when_its_selection_is_used(self):
        block = SimpleNamespace(text='a')

        def clean(blocks):
            if blocks:
                raise ValueError('cleanup failed')
            return 'original image'

        preparation = ParallelInpainting([block], clean)
        with preparation:
            pass
        with self.assertRaisesRegex(ValueError, 'cleanup failed'):
            preparation.finish([block])
        self.assertEqual(preparation.finish([]), 'original image')


if __name__ == '__main__':
    unittest.main()
