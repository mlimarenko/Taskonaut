"""Cross-budget admission does not retain partial reservations."""

import unittest

from app.context_budget import (
    SourceContextBudget,
    SourceContextBudgetExceeded,
    admit_source_chunk,
    admit_source_items,
    admit_source_page,
    admit_source_request,
)
from app.context_contracts import ContextLimits


class SourceContextBudgetAtomicTests(unittest.TestCase):
    def test_later_deadline_rolls_back_reservations_but_counts_wire(self):
        limits = ContextLimits(requests=1, pages=1, items=1, bytes=2, seconds=5)
        for method, metric, argument in ((admit_source_request, 'requests', None),
                                         (admit_source_page, 'pages', None),
                                         (admit_source_items, 'items', 1),
                                         (admit_source_chunk, 'wire_bytes', b'x')):
            with self.subTest(metric=metric):
                now = [0.0]
                first = SourceContextBudget(limits, clock=lambda: 0.0)
                later = SourceContextBudget(limits, clock=lambda now=now: now[0])
                now[0] = 6.0
                with self.assertRaises(SourceContextBudgetExceeded):
                    method((first, later)) if argument is None else method((first, later), argument)
                observed = 1 if metric == 'wire_bytes' else 0
                self.assertEqual(first.usage()[metric], observed)
                self.assertEqual(later.usage()[metric], observed)

    def test_later_limit_refusal_preserves_first_budget(self):
        limits = ContextLimits(requests=1, pages=1, items=1, bytes=2, seconds=5)
        first, later = SourceContextBudget(limits), SourceContextBudget(limits)
        admit_source_request((later,))
        with self.assertRaises(SourceContextBudgetExceeded):
            admit_source_request((first, later))
        self.assertEqual(first.usage()['requests'], 0)
        self.assertEqual(later.usage()['requests'], 1)

    def test_rejected_chunk_counts_wire_without_extending_buffer(self):
        limits = ContextLimits(requests=2, pages=2, items=2, bytes=2, seconds=5)
        first, later = SourceContextBudget(limits), SourceContextBudget(limits)
        retained = bytearray()
        chunk = '界'.encode()
        with self.assertRaises(SourceContextBudgetExceeded):
            admit_source_chunk((first, later), chunk)
            retained.extend(chunk)
        self.assertEqual(retained, b'')
        self.assertEqual(first.usage()['wire_bytes'], len(chunk))
        self.assertEqual(later.usage()['wire_bytes'], len(chunk))
        with self.assertRaises(SourceContextBudgetExceeded) as error:
            admit_source_request((first, later))
        self.assertEqual(error.exception.reason, 'limit_bytes')
        self.assertEqual(first.usage()['requests'], 0)
        self.assertEqual(later.usage()['requests'], 0)

    def test_later_chunk_cap_preserves_first_buffer_reservation(self):
        generous = ContextLimits(requests=2, pages=2, items=2, bytes=10, seconds=5)
        narrow = ContextLimits(requests=2, pages=2, items=2, bytes=2, seconds=5)
        first, later = SourceContextBudget(generous), SourceContextBudget(narrow)
        with self.assertRaises(SourceContextBudgetExceeded):
            admit_source_chunk((first, later), b'abc')
        self.assertEqual((first.usage()['wire_bytes'], later.usage()['wire_bytes']), (3, 3))
        first.admit_chunk(b'1234567')
        self.assertEqual(first.usage()['wire_bytes'], 10)
        with self.assertRaises(SourceContextBudgetExceeded):
            first.admit_chunk(b'x')
        self.assertEqual(first.usage()['wire_bytes'], 11)
