"""
Off-device tests for Program_Files/PeriodicSampler.py (no Raspberry Pi hardware needed).

Run from the repository root:
    python3 -m unittest discover -s Tests -v
"""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "Program_Files"))

from PeriodicSampler import PeriodicSampler, BufferedLineWriter


class PeriodicSamplerTests(unittest.TestCase):

	def runSampler(self, duration_sec, sample_function, period_sec=0.02):
		sampler = PeriodicSampler(period_sec, sample_function, align_to_wall_clock=False, use_realtime_priority=False)
		sampler.start()
		time.sleep(duration_sec)
		sampler.stop()
		self.assertFalse(sampler.is_alive())
		self.assertIsNone(sampler.error)
		return sampler


	def test_samples_stay_on_fixed_grid(self):
		calls = []
		def sample(index, elapsed):
			calls.append((index, elapsed))
			time.sleep(0.005) # Work that takes a quarter of the period

		self.runSampler(1.0, sample)

		self.assertGreaterEqual(len(calls), 45)
		# Consecutive slots, no gaps
		self.assertEqual([c[0] for c in calls], list(range(len(calls))))
		# Each sample starts close to index * period: no drift over time
		for index, elapsed in calls:
			self.assertAlmostEqual(elapsed, index * 0.02, delta=0.015)


	def test_overrun_skips_slots_instead_of_drifting(self):
		calls = []
		def sample(index, elapsed):
			calls.append((index, elapsed))
			if (index == 5):
				time.sleep(0.07) # Overrun by several periods

		sampler = self.runSampler(0.5, sample)

		indexes = [c[0] for c in calls]
		self.assertIn(5, indexes)
		next_index = indexes[indexes.index(5) + 1]
		self.assertGreater(next_index, 6)
		self.assertEqual(sampler.getStats()["missed_count"], next_index - 6)
		# Samples after the overrun are back on the original grid
		for index, elapsed in calls:
			self.assertAlmostEqual(elapsed, index * 0.02, delta=0.015)


	def test_exceptions_are_counted_and_sampling_continues(self):
		calls = []
		def sample(index, elapsed):
			calls.append(index)
			if (index % 2 == 0):
				raise IOError("simulated I2C error")

		sampler = self.runSampler(0.3, sample)
		stats = sampler.getStats()

		self.assertGreater(len(calls), 10)
		self.assertEqual(stats["sample_count"], len(calls))
		self.assertEqual(stats["failed_count"], len([i for i in calls if i % 2 == 0]))
		self.assertIsInstance(stats["last_exception"], IOError)


	def test_stats_reset_keeps_totals(self):
		sampler = self.runSampler(0.2, lambda index, elapsed: None)
		count = sampler.getStats(reset=True)["sample_count"]
		self.assertGreater(count, 0)
		stats = sampler.getStats()
		self.assertEqual(stats["sample_count"], 0)
		self.assertEqual(stats["total_sample_count"], count)


	def test_wall_clock_alignment(self):
		wall_times = []
		sampler = PeriodicSampler(0.1, lambda index, elapsed: wall_times.append(time.time()), align_to_wall_clock=True, use_realtime_priority=False)
		sampler.start()
		time.sleep(0.45)
		sampler.stop()

		self.assertGreater(len(wall_times), 2)
		for t in wall_times:
			offset = t % 0.1
			self.assertLess(min(offset, 0.1 - offset), 0.015)


class BufferedLineWriterTests(unittest.TestCase):

	def test_lines_written_in_order(self):
		with tempfile.TemporaryDirectory() as tmp_dir:
			path = os.path.join(tmp_dir, "out.csv")
			with open(path, "w") as fid:
				fid.write("header\n")

			writer = BufferedLineWriter(path, flush_interval_sec=0.05)
			writer.start()
			for i in range(500):
				writer.writeLine("line,%d" % i)
			time.sleep(0.1)
			writer.stop()

			self.assertIsNone(writer.error)
			with open(path) as fid:
				lines = fid.read().splitlines()
			self.assertEqual(lines[0], "header")
			self.assertEqual(lines[1:], ["line,%d" % i for i in range(500)])


	def test_data_flushed_periodically_before_stop(self):
		with tempfile.TemporaryDirectory() as tmp_dir:
			path = os.path.join(tmp_dir, "out.csv")
			writer = BufferedLineWriter(path, flush_interval_sec=0.05)
			writer.start()
			writer.writeLine("first")
			time.sleep(0.2)
			with open(path) as fid:
				self.assertEqual(fid.read(), "first\n")
			writer.stop()


	def test_error_is_reported(self):
		writer = BufferedLineWriter("/nonexistent_dir/out.csv")
		writer.start()
		writer.join(1.0)
		self.assertIsNotNone(writer.error)


if __name__ == "__main__":
	unittest.main()
