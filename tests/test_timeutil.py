import unittest

from graycut.timeutil import frames, snap


class FrameTimeTests(unittest.TestCase):
    def tearDown(self):
        frames.cache_clear()

    def test_repeated_frame_boundaries_keep_exact_rounding_and_timebase(self):
        cases = [(1 / 60, 30, 0), (3 / 60, 30, 2), (5 / 60, 30, 2),
                 (-3 / 60, 30, -2), (3600.1, 30, 108003),
                 (1 / 60, 60, 1), (3 / 60, 60, 3), (5 / 60, 60, 5)]
        for _ in range(2):
            for seconds, timebase, expected in cases:
                self.assertEqual(frames(seconds, timebase), expected)
        self.assertEqual(snap(1, 1, 30), (30, 31))
        self.assertEqual(snap(1, 1, 60), (60, 61))

    def test_frame_cache_is_bounded_and_invalid_times_still_fail(self):
        for seconds in range(9000):
            self.assertEqual(frames(seconds, 30), seconds * 30)
        self.assertEqual(frames.cache_info().currsize, 8192)
        for seconds in [float('nan'), float('inf'), float('-inf')]:
            with self.assertRaises((ValueError, OverflowError)):
                frames(seconds, 30)
        self.assertEqual(frames(0, 30), 0)


if __name__ == '__main__':
    unittest.main()
