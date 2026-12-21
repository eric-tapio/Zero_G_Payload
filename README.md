# Zero_G_Payload
This repository is for Zero G Payload code

## Telemetry timing

Telemetry is recorded only during an experiment (Record mode, record switch on),
together with video. In Standby mode the video is off and no telemetry is
recorded. The telemetry file and its header are created once at startup.

While recording, telemetry is sampled on a fixed time grid (default 10 Hz, `SAMPLE_RATE_HZ` in
`Program_Files/run_zero_g_experiment_unit.py`) by a dedicated sampler thread in
`Program_Files/PeriodicSampler.py`. Each sample is scheduled at
`start + n * period`, so timing errors never accumulate, and samples land on
wall-clock multiples of the period (e.g. `.0`, `.1`, `.2` s at 10 Hz).

- Video recording, the record switch and file rollovers run on the main thread
  and no longer delay samples.
- Telemetry rows are written by a background thread and flushed to the SD card
  every `TELEMETRY_FLUSH_INTERVAL_SEC`.
- Each row ends with the battery voltage, read from the ADS1115 (channel A0,
  continuous mode) on every sample. The voltage divider in front of the ADC is
  set by `BATTERY_DIVIDER_RATIO` (Vout / Vin, currently 1/4).
- The `Elapsed Time [sec]` column is monotonic time since the current
  experiment (Record mode) started. If a sample ever overruns, the next slot is skipped rather than
  shifting the grid, so a missed sample shows as a 0.2 s step in this column.
- Sampler timing statistics (missed slots, failed reads, wake-up lateness) are
  printed every `SAMPLER_STATS_PRINT_INTERVAL_SEC`, and a summary is written to
  the action log at the end of each experiment.

Off-device tests for the sampler: `python3 -m unittest discover -s Tests -v`

## Data and logging notes

- Telemetry columns: the BNO055 quaternion is saved in w, x, y, z order;
  acceleration and gravity are in m/s^2, gyro in rad/s, magnetometer in uT.
  Dates are `yyyy-mm-dd` and times `HH:MM:SS.SS`, zero padded.
- Each video file start is written to the action log with the telemetry
  `Elapsed Time`, so video and data can be lined up (to within about a frame).
- The record switch must hold a new position for `SWITCH_DEBOUNCE_SEC` (0.2 s)
  before the mode changes.
- Free SD card space is checked whenever a video file starts: a warning is
  logged below `LOW_FREE_SPACE_WARNING_MB`, and below
  `MIN_FREE_SPACE_TO_RECORD_MB` video stops while telemetry keeps recording.
- Python library versions are pinned in
  `Scripts/zero_g_payload_requirements.txt`.
