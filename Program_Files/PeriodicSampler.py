"""
Fixed-rate sampling helpers for the Zero G Payload.

Python on Linux has no true timer interrupt (ISR), so the closest equivalent is
a dedicated thread that wakes on an absolute schedule: start + n * period.
Every deadline is computed from the start time, not from the previous wake-up,
so timing errors never accumulate. A slow sample does not push later samples
back, and the sample grid stays locked to the requested rate (e.g. 10 Hz).

Two classes live here:
  PeriodicSampler    - calls a function at a fixed rate on its own thread and
                       keeps timing statistics (lateness, overruns, failures).
  BufferedLineWriter - writes text lines to a file on its own thread, so slow
                       SD-card writes never delay a sample.
"""

import math
import os
import queue
import threading
import time


class PeriodicSampler(threading.Thread):
	"""
	Calls sample_function(sample_index, elapsed_sec) every period_sec seconds.

	sample_index is the slot number on the fixed time grid (0, 1, 2, ...). If a
	slot has to be skipped because the previous sample overran, the index jumps,
	so gaps are visible in the data. elapsed_sec is the monotonic time since the
	sampler started, measured when the sample began.
	"""

	def __init__(self, period_sec, sample_function, name="PeriodicSampler",
			align_to_wall_clock=True, use_realtime_priority=True, realtime_priority=50,
			late_tolerance_fraction=0.5):
		super().__init__(name=name, daemon=True)

		if (period_sec <= 0):
			raise ValueError("period_sec must be positive")

		self.period_sec = period_sec
		self.sample_function = sample_function
		self.align_to_wall_clock = align_to_wall_clock
		self.use_realtime_priority = use_realtime_priority
		self.realtime_priority = realtime_priority
		# A slot may still run late by up to this fraction of a period; beyond it the slot is skipped
		self.late_tolerance_sec = late_tolerance_fraction * period_sec

		self._stop_event = threading.Event()
		self._stats_lock = threading.Lock()

		self.error = None
		self.realtime_priority_enabled = False
		self.start_monotonic = None

		# Totals since the sampler started (never reset)
		self.total_sample_count = 0
		self.total_failed_count = 0
		self.total_missed_count = 0

		self.__resetStats()


	def __resetStats(self):
		self.sample_count = 0       # Samples attempted
		self.failed_count = 0       # Samples where sample_function raised
		self.missed_count = 0       # Grid slots skipped because a sample overran
		self.sum_late_sec = 0.0     # Wake-up lateness relative to the deadline
		self.max_late_sec = 0.0
		self.max_duration_sec = 0.0 # Longest time spent inside sample_function
		self.last_exception = None


	def stop(self, timeout=2.0):
		self._stop_event.set()
		if (self.is_alive()):
			self.join(timeout)


	def getStats(self, reset=False):
		with self._stats_lock:
			count = self.sample_count
			stats = {
				"sample_count": count,
				"failed_count": self.failed_count,
				"missed_count": self.missed_count,
				"avg_late_ms": (1000.0 * self.sum_late_sec / count) if count else 0.0,
				"max_late_ms": 1000.0 * self.max_late_sec,
				"max_duration_ms": 1000.0 * self.max_duration_sec,
				"last_exception": self.last_exception,
				"realtime_priority": self.realtime_priority_enabled,
				"total_sample_count": self.total_sample_count,
				"total_failed_count": self.total_failed_count,
				"total_missed_count": self.total_missed_count,
			}
			if (reset):
				self.__resetStats()
		return stats


	def formatStats(self, stats=None):
		if (stats is None):
			stats = self.getStats()
		return ("%d samples at %.1f Hz, %d missed slots, %d failed reads, wake-up lateness avg %.2f ms / max %.2f ms, longest sample %.1f ms" %
			(stats["sample_count"], 1.0 / self.period_sec, stats["missed_count"], stats["failed_count"],
			stats["avg_late_ms"], stats["max_late_ms"], stats["max_duration_ms"]))


	def formatTotals(self):
		stats = self.getStats()
		return ("%d samples at %.1f Hz, %d missed slots, %d failed reads" %
			(stats["total_sample_count"], 1.0 / self.period_sec, stats["total_missed_count"], stats["total_failed_count"]))


	def __trySetRealtimePriority(self):
		# On Linux, pid 0 means "the calling thread". This needs root (the systemd
		# service runs as root). It is best effort: without it the sampler still
		# works, just with somewhat more jitter when the CPU is busy.
		if not (self.use_realtime_priority):
			return
		try:
			os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(self.realtime_priority))
			self.realtime_priority_enabled = True
		except (AttributeError, PermissionError, OSError):
			self.realtime_priority_enabled = False


	def run(self):
		try:
			self.__trySetRealtimePriority()

			period = self.period_sec
			start = time.monotonic()
			if (self.align_to_wall_clock):
				# Delay the first deadline so samples land on wall-clock multiples of the
				# period (e.g. hh:mm:ss.0, .1, .2 ... at 10 Hz), which keeps logged times tidy.
				start += (period - (time.time() % period)) % period
			self.start_monotonic = start

			slot = 0
			while not (self._stop_event.is_set()):
				deadline = start + slot * period
				delay = deadline - time.monotonic()
				if (delay > 0):
					if (self._stop_event.wait(delay)):
						break

				wake = time.monotonic()
				failed = False
				exception = None
				try:
					self.sample_function(slot, wake - start)
				except Exception as e:
					failed = True
					exception = e
				done = time.monotonic()

				with self._stats_lock:
					late = max(0.0, wake - deadline)
					self.sample_count += 1
					self.total_sample_count += 1
					self.sum_late_sec += late
					if (late > self.max_late_sec):
						self.max_late_sec = late
					duration = done - wake
					if (duration > self.max_duration_sec):
						self.max_duration_sec = duration
					if (failed):
						self.failed_count += 1
						self.total_failed_count += 1
						self.last_exception = exception

				# Move to the next slot. If we are already too far behind it, skip
				# slots so we stay on the original grid instead of drifting.
				slot += 1
				lateness = done - (start + slot * period)
				if (lateness > self.late_tolerance_sec):
					skipped = int(math.ceil((lateness - self.late_tolerance_sec) / period))
					slot += skipped
					with self._stats_lock:
						self.missed_count += skipped
						self.total_missed_count += skipped

		except BaseException as e:
			# Surface the problem to the main thread, which checks .error
			self.error = e


_STOP_SENTINEL = object()


class BufferedLineWriter(threading.Thread):
	"""
	Appends lines to a file from a background thread.

	The file stays open (instead of being opened and closed for every line), and
	is flushed and fsync'ed every flush_interval_sec so at most that much data is
	lost if power is cut.
	"""

	def __init__(self, file_path, flush_interval_sec=1.0, use_fsync=True, name="BufferedLineWriter"):
		super().__init__(name=name, daemon=True)
		self.file_path = file_path
		self.flush_interval_sec = flush_interval_sec
		self.use_fsync = use_fsync
		self._queue = queue.SimpleQueue()
		self.error = None
		self.lines_written = 0


	def writeLine(self, line):
		self._queue.put(line)


	def stop(self, timeout=5.0):
		self._queue.put(_STOP_SENTINEL)
		if (self.is_alive()):
			self.join(timeout)


	def __flush(self, fid):
		fid.flush()
		if (self.use_fsync):
			os.fsync(fid.fileno())


	def run(self):
		try:
			with open(self.file_path, 'a', encoding="UTF-8", newline='') as fid:
				next_flush = time.monotonic() + self.flush_interval_sec
				stopping = False
				while not (stopping):
					timeout = max(0.0, next_flush - time.monotonic())
					try:
						item = self._queue.get(timeout=timeout)
					except queue.Empty:
						item = None

					# Write this item plus anything else already waiting
					while (item is not None):
						if (item is _STOP_SENTINEL):
							stopping = True
							break
						fid.write(item)
						fid.write("\n")
						self.lines_written += 1
						try:
							item = self._queue.get_nowait()
						except queue.Empty:
							item = None

					if (stopping or time.monotonic() >= next_flush):
						self.__flush(fid)
						next_flush = time.monotonic() + self.flush_interval_sec

		except BaseException as e:
			self.error = e
