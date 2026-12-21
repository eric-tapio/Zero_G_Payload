import RPi.GPIO as GPIO
import os
from os.path import join

import board
import busio
import time
from datetime import datetime
import signal
import struct

import adafruit_bno055
#import adafruit_ds1307
# The "advanced" driver is a superset of "basic" and adds standby_period, needed for continuous (normal) mode
from adafruit_bme280 import advanced as adafruit_bme280
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn
from adafruit_ads1x15.ads1x15 import Mode as ADS_Mode

import logging
import math
import sys

import threading

from FileIO import *
#from FileHandler import *
from VideoHandler import *
from JsonFileIO import *
from PeriodicSampler import PeriodicSampler, BufferedLineWriter

RED_LED_PIN = 22
GREEN_LED_PIN = 23
EXP_LIGHT_PIN = 27

REC_SWITCH_INPUT_PIN = 0
REC_CONTROL_INPUT_PIN = 4
REC_SENSE_INPUT_PIN = 27

SENSOR_CAL_INDEX = 0
GYRO_CAL_INDEX = 1
ACCEL_CAL_INDEX = 2
MAG_CAL_INDEX = 3

HIGH_VALUE = 1
LOW_VALUE = 0

ADC_ADDRESS = 0x48
ADC_GAIN = 2
# Battery voltage is read on ADC channel A0. Library v2 names it ADS.P0; v3 removed that name, but the value is 0 in both.
BATTERY_ADC_PIN = getattr(ADS, "P0", 0)
# Battery voltage divider: Vout = BATTERY_DIVIDER_RATIO * Vin, where Vout is measured by the ADC.
# With ADC_GAIN = 2 the ADC range is +/-2.048 V, so a 1/4 divider measures battery voltages up to about 8.19 V.
BATTERY_DIVIDER_RATIO = 1.0 / 4.0

RECORD_STATE_SW_VALUE = HIGH_VALUE
SWITCH_DEBOUNCE_SEC = 0.2 # The record switch must hold a new position this long before the mode changes
STANDBY_STATE_SW_VALUE = LOW_VALUE

INIT_MODE = 0
STANDBY_MODE = 1
RECORD_MODE = 2

# Fixed-rate telemetry sampling
SAMPLE_RATE_HZ = 10.0                 # Telemetry samples per second, on a fixed time grid
MODE_UPDATE_RATE_HZ = 10.0            # How often the record switch and video rollover are checked
MAX_SAMPLE_ATTEMPTS = 3               # Sensor read retries within one sample slot
TELEMETRY_FLUSH_INTERVAL_SEC = 1.0    # Telemetry is flushed to the SD card this often (max data lost on power cut)
SAMPLER_STATS_PRINT_INTERVAL_SEC = 60 # How often sampler timing statistics are printed
SAMPLER_USE_REALTIME_PRIORITY = True  # Best effort; requires root, which the systemd service has
PYTHON_THREAD_SWITCH_INTERVAL_SEC = 0.001 # Python default is 0.005; shorter lets the sampler thread take over sooner when another thread is busy
USE_BNO055_BURST_READ = True          # Read all BNO055 outputs in one I2C transaction (set False to use the driver properties)
BME280_SEA_LEVEL_PRESSURE_HPA = 1013.25

# BNO055 register block 0x08 (ACC_DATA_X_LSB) through 0x35 (CALIB_STAT), read in one transaction
BNO055_BURST_START_REGISTER = 0x08
BNO055_BURST_STRUCT = struct.Struct("<3h3h3h3h4h3h3hbB") # accel, mag, gyro, euler, quaternion (w,x,y,z), linear accel, gravity, temp, calib status
BNO055_ACCEL_SCALE = 1.0 / 100.0                # m/s^2 per LSB
BNO055_MAG_SCALE = 1.0 / 16.0                   # uT per LSB
BNO055_GYRO_SCALE = 0.001090830782496456        # rad/s per LSB (1/900)
BNO055_QUAT_SCALE = 1.0 / (1 << 14)             # unitless per LSB

VERBOSE_MODE = False
DISPLAY_WARNINGS = False

# Column order must match __sampleTelemetry(). Units are those returned by the sensors:
# BNO055 quaternion is saved in w, x, y, z order; accel and gravity in m/s^2; gyro in rad/s; magnetometer in microteslas
TELEMETRY_FILE_HEADER = ("Date [yyyy-mm-dd],Time [HH:MM:SS.SS],Temp [deg C],Humidity [%],Pressure [hPa],Altitude [m],"
	"Quaternion Quality [unitless],Quaternion_w [unitless],Quaternion_x [unitless],Quaternion_y [unitless],Quaternion_z [unitless],"
	"Gyro Quality [unitless],Gyro_x [rad/sec],Gyro_y [rad/sec],Gyro_z [rad/sec],"
	"Accelerometer Quality [unitless],Accel_x [m/sec^2],Accel_y [m/sec^2],Accel_z [m/sec^2],G_x [m/sec^2],G_y [m/sec^2],G_z [m/sec^2],"
	"Magnetometer Quality [unitless],M_x [uT],M_y [uT],M_z [uT],"
	"Elapsed Time [sec],Battery Voltage [V]")
ACTION_FILE_HEADER = "Date [yyyy-mm-dd],Time [HH:MM:SS.SS],Action"
BATTERY_TELEMETRY_FILE_HEADER = "Date [yyyy-mm-dd],Time [HH:MM:SS.SS],Battery Voltage [V],Battery Level [%]"



def formatDate(dt, delimeter="_"):
	return "%04d%c%02d%c%02d" % (dt.year, delimeter, dt.month, delimeter, dt.day)


def formatTime(dt, delimeter="_", include_ms_field=True):
	if (include_ms_field):
		# Round the microseconds to hundredths of a second (0 to 99)
		hundredths = round(dt.microsecond / 10000)
		if (hundredths == 100):
			hundredths = 99
		return "%02d%c%02d%c%02d.%02d" % (dt.hour, delimeter, dt.minute, delimeter, dt.second, hundredths)
	return "%02d%c%02d%c%02d" % (dt.hour, delimeter, dt.minute, delimeter, dt.second)


def joinValues(values):
	return ",".join([str(v) for v in values])


class ZeroGStopRequested(KeyboardInterrupt):
	# Raised from the SIGTERM handler (e.g. "systemctl stop") so the unit shuts down cleanly
	pass


class ZeroGUnit():
	def __init__(self, is_exp_unit):
		if (VERBOSE_MODE):
			print(" ~ Constructing Zero G Unit Object ...")

		self.is_exp_unit = is_exp_unit
		self.TlmFileIo = FileIO()
		self.BattFileIo = FileIO()
		self.ActFileIo = FileIO()
		self.JsonFileIo = JsonFileIO()

		self.data_output_base_dir = "/home/zerog/Zero_G_Payload/Unit_Output_Data"
		self.data_output_dir = os.path.join(self.data_output_base_dir, "Data")
		self.video_output_dir = os.path.join(self.data_output_base_dir, "Video")
		self.bno055_cal_file_dir = "/home/zerog/Zero_G_Payload/Sensor_Calibration_Data"
		self.bno055_cal_filename = "BNO055_Calibration_File.json"
		self.VH = VideoHandler(self.video_output_dir, self.__logVideoEvent)

		self.current_mode = None
		self.sampler = None
		self.pending_switch_state = None # Record switch reading waiting to be confirmed (debounce)
		self.pending_switch_since = None
		self.tlm_writer = None
		self.bno055_burst_buffer = bytearray(BNO055_BURST_STRUCT.size)
		if (VERBOSE_MODE):					
			self.VH.print()

		self.printUnitIdentity()


	def print(self):
		if (VERBOSE_MODE):
			print(" ~ Printing Zero G Unit Object ...")
		
		self.printUnitIdentity()

		print("     Is Exp. Unit is: {}".format(self.is_exp_unit))
		print("     Current Mode is: {}".format(self.current_mode))
		print("     Data Output Dir is: {}".format(self.data_output_dir))
		print("     Video Output Dir is: {}".format(self.video_output_dir))
		
		return


	def printUnitIdentity(self):
		print(" ~ Note: This unit is being run as an Hand-held EXPERIMENT AND AUXILIARY SENSOR SUPERSET UNIT ...")
		return


	def __transitionToInitMode(self):
		if (VERBOSE_MODE):
			print(" ~ Transitioning to Init Mode ...")
		self.current_mode = INIT_MODE

		self.__initializeSystem()
		self.__loadBno055CalData()
		if (USE_BNO055_BURST_READ):
			self.__printBno055ReadComparison()
		self.__turnExperimentLightOff()

		# Get the current date & Time
		current_time = self.__getFormattedRtcTime(":")
		self.current_date = self.__getFormattedRtcDate("-")

		#print(" ~ In __transitionToInitMode, self.current_date is: " + str(self.current_date))

		# Create output directories
		self.__createOutputDirs()

		# Create the telemetry data file (data is only written to it in Record mode)
		self.__initializeDataRecording()
		
		# Start Action Logging
		self.__startActionLogging()

		# Log to the action file that the system was initialized
		self.__logAction(current_time, "Transitioned to Init Mode")

		# Start Battery Telemetry recording
		self.__startBatteryTelemetryRecording()
		
		# Record the current battery telemetry
		self.__recordBatteryTelemetry(current_time)

		return


	def __transitionToStandbyMode(self):
		if (VERBOSE_MODE):
			print(" ~ Transitioning to Standby Mode ...")
		self.current_mode = STANDBY_MODE

		# Stop data recording: no telemetry is recorded outside of an experiment
		sampler_summary = self.__stopDataRecording()

		# Get the current RTC time
		current_time = self.__getFormattedRtcTime(":")
		#print(" ~ In __transitionToStandbyMode, current_time is: " + str(current_time))

		# Log to the action file change in mode
		if (sampler_summary is not None):
			print(" ~ " + sampler_summary)
			self.__logAction(current_time, sampler_summary.replace(",", ";"))
		self.__logAction(current_time, "Transitioned to Standby Mode")

		# Record the current battery telemetry
		self.__recordBatteryTelemetry(current_time)

		# Turn green LED on and red LED off
		self.__setLedState(GREEN_LED_PIN, HIGH_VALUE)
		self.__setLedState(RED_LED_PIN, LOW_VALUE)
		self.__turnExperimentLightOff()

		# Stop video recording
		self.__stopVideoRecording()

		return
		

	def __transitionToRecordMode(self, current_time_struct):
		if (VERBOSE_MODE):
			print(" ~ Transitioning to Record Mode ...")

		self.current_mode = RECORD_MODE

		# Start data recording first; the sampler runs on its own thread, so starting the camera below does not delay it
		self.__startDataRecording()

		# Get the current RTC time
		current_time = self.__getFormattedRtcTime(":")
		#print(" ~ In __transitionToStandbyMode, current_time is: " + str(current_time))

		# Log to the action file change in mode
		self.__logAction(current_time, "Transitioned to Record Mode")

		# Record the current battery telemetry
		self.__recordBatteryTelemetry(current_time)

		# Turn green LED off and red LED on
		self.__setLedState(GREEN_LED_PIN, LOW_VALUE)
		self.__setLedState(RED_LED_PIN, HIGH_VALUE)

		self.__turnExperimentLightOn()

		# Start video recording
		self.__startVideoRecording(current_time_struct)
		
		return


	def __initializeSystem(self):
		if (VERBOSE_MODE):
			print(" ~ Initializing System ...")

		# Set output mode
		GPIO.setmode(GPIO.BCM)
		
		# Set pin directions
		# Inputs
		# Enable R Pi pulldowns on inputs

		# Determine which rec input source to use
		# For the hand-held units, this is not necessary
		# The switch is the only source in this case
		#self.__enableRecInputSource()
		self.__enableRecSwitchControl()

		# Outputs
		GPIO.setup(GREEN_LED_PIN, GPIO.OUT)
		GPIO.setup(RED_LED_PIN, GPIO.OUT)
		GPIO.setup(EXP_LIGHT_PIN, GPIO.OUT)

		# Initialize outputs
		GPIO.output(GREEN_LED_PIN, GPIO.LOW)
		GPIO.output(RED_LED_PIN, GPIO.LOW)
		GPIO.output(EXP_LIGHT_PIN, GPIO.LOW)

		# Start I2C devices
		self.__startI2cDevices()

		return


	def __turnExperimentLightOn(self):
		if (VERBOSE_MODE):
			print(" ~ Turning ON Experiment Light ...")

		GPIO.output(EXP_LIGHT_PIN, GPIO.HIGH)

		return
		

	def __turnExperimentLightOff(self):
		if (VERBOSE_MODE):
			print(" ~ Turning OFF Experiment Light ...")

		GPIO.output(EXP_LIGHT_PIN, GPIO.LOW)

		return


	def __enableRecSwitchControl(self):		
		if (VERBOSE_MODE):
			print(" ~ Enabling Rec Switch Control for Handheld Units ...")

		GPIO.setup(REC_SWITCH_INPUT_PIN, GPIO.IN)
		self.rec_control_input_pin_enabled = False

		return


	def __enableRecInputSource(self):
		if (VERBOSE_MODE):
			print(" ~ Enabling Rec Input Source ...")

		if (1):
			# Enable the sense input pin
			GPIO.setup(REC_SENSE_INPUT_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)
	
			# Get the sense input pin state to determine the source to enable
			sense_state = self.__getVideoRecordSenseState()
			
			#print(" -> getVideoRecordSenseState is: " + str(sense_state))

			if (sense_state == HIGH_VALUE):
				if (VERBOSE_MODE):
					print(" ~ Enabling Rec Switch as Input Source ...")
				# Then since internal pullups are enabled, the unit is not attached to the payload enclosure
				# As a result, enable the record switch
				GPIO.setup(REC_SWITCH_INPUT_PIN, GPIO.IN) # Note no pud needed here
				self.rec_control_input_pin_enabled = False
			else:
				# The unit is attached to the payload enclosure, so enable the rec control input pin
				if (VERBOSE_MODE):
					print(" ~ Enabling Rec Control Input Pin as Input Source ...")
				GPIO.setup(REC_CONTROL_INPUT_PIN, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
				self.rec_control_input_pin_enabled = True

			#print(" -> rec_control_input_pin_enabled is: " + str(self.rec_control_input_pin_enabled))
		return


	def __createOutputDirs(self):
		if (VERBOSE_MODE):
			print(" ~ Creating Output Dirs ...")

		self.TlmFileIo.createDirs(self.data_output_dir)
		self.TlmFileIo.createDirs(self.video_output_dir)

		return


	def __loadBno055CalData(self):
		if (VERBOSE_MODE):
			print(" ~ Loading BNO055 Cal Data ...")

		cal_data = self.JsonFileIo.readJsonFile(self.bno055_cal_file_dir, self.bno055_cal_filename)

		# Assign the cal data values
		self.bno055.Offsets_Magnetometer = cal_data["Offsets_Magnetometer"]
		self.bno055.Offsets_Gyroscope = cal_data["Offsets_Gyroscope"]
		self.bno055.Offsets_Accelerometer = cal_data["Offsets_Accelerometer"]

		
		if (VERBOSE_MODE):
			print(" ~ BNO055 Cal Data Loaded!")
		
		return


	def __generateTelemetryFileName(self):
		if (VERBOSE_MODE):
			print(" ~ Generating Data File Name ...")

		formatted_date = self.__getFormattedRtcDate()
		
		file_basename = "Experiment_Unit_Telemetry_"

		data_file_name = file_basename + str(formatted_date) + ".csv"

		return data_file_name


	def __startVideoRecording(self, current_time):
		if (VERBOSE_MODE):
			print(" ~ Starting Video Recording ...")

		self.VH.startRecording(current_time)

		return


	def __stopVideoRecording(self):
		if (VERBOSE_MODE):
			print(" ~ Stopping Video Recording ...")
		self.VH.stopRecording()

		return


	def __initializeDataRecording(self):
		if (VERBOSE_MODE):
			print(" ~ Initializing Data Recording ...")

		# The data file (and its header) is created only once, during initialization.
		# Data is then appended to it only while in Record mode.
		data_file_name = self.__generateTelemetryFileName()
		self.TlmFileIo.appendFileAndAddFileHeader(self.data_output_dir, data_file_name, TELEMETRY_FILE_HEADER)
		self.tlm_file_path = os.path.join(self.data_output_dir, data_file_name)

		if (1):
			print(" ~ Data file name is: " + str(data_file_name))

		return data_file_name


	def __startDataRecording(self):
		# Called when entering Record mode
		if (VERBOSE_MODE):
			print(" ~ Starting Data Recording ...")

		if (self.sampler is not None):
			return

		# Telemetry lines are written by a background thread so SD card writes never delay a sample
		self.tlm_writer = BufferedLineWriter(self.tlm_file_path, TELEMETRY_FLUSH_INTERVAL_SEC)
		self.tlm_writer.start()

		# Sensors are sampled on their own thread at a fixed rate, independent of the mode loop and video
		self.sampler = PeriodicSampler(1.0 / SAMPLE_RATE_HZ, self.__sampleTelemetry, name="TelemetrySampler", use_realtime_priority=SAMPLER_USE_REALTIME_PRIORITY)
		self.sampler.start()
		self.next_stats_print_time = time.monotonic() + SAMPLER_STATS_PRINT_INTERVAL_SEC

		print(" ~ Sampling telemetry at %.1f Hz" % SAMPLE_RATE_HZ)

		return


	def __stopDataRecording(self):
		# Called when leaving Record mode. Stopping the writer flushes the data to the SD card.
		if (VERBOSE_MODE):
			print(" ~ Stopping Data Recording ...")

		summary = None
		if (self.sampler is not None):
			self.sampler.stop()
			summary = "Telemetry sampler stopped: " + self.sampler.formatTotals()
			self.sampler = None

		if (self.tlm_writer is not None):
			self.tlm_writer.stop()
			self.tlm_writer = None

		return summary


	def __logVideoEvent(self, message):
		# Called by the VideoHandler. Adds the telemetry Elapsed Time so video and data can be lined up.
		if ((self.sampler is not None) and (self.sampler.start_monotonic is not None)):
			message += "; telemetry elapsed time %.3f sec" % (time.monotonic() - self.sampler.start_monotonic)
		self.__logAction(self.__getFormattedRtcTime(":"), message.replace(",", ";"))
		return


	def __checkBackgroundThreads(self):
		# Errors in the sampler or writer threads are re-raised here so the main error handling sees them
		if ((self.sampler is not None) and (self.sampler.error is not None)):
			raise RuntimeError("Telemetry sampler thread failed: %r" % (self.sampler.error,))
		if ((self.tlm_writer is not None) and (self.tlm_writer.error is not None)):
			raise RuntimeError("Telemetry writer thread failed: %r" % (self.tlm_writer.error,))
		if ((self.sampler is not None) and not (self.sampler.is_alive())):
			raise RuntimeError("Telemetry sampler thread stopped unexpectedly")
		if ((self.tlm_writer is not None) and not (self.tlm_writer.is_alive())):
			raise RuntimeError("Telemetry writer thread stopped unexpectedly")
		return


	def __printSamplerStatsPeriodically(self):
		if ((self.sampler is None) or (time.monotonic() < self.next_stats_print_time)):
			return
		self.next_stats_print_time += SAMPLER_STATS_PRINT_INTERVAL_SEC

		stats = self.sampler.getStats(reset=True)
		print(" ~ Telemetry (last %d s): %s" % (SAMPLER_STATS_PRINT_INTERVAL_SEC, self.sampler.formatStats(stats)))
		if ((stats["failed_count"] > 0) and (stats["last_exception"] is not None)):
			print("   Last sensor read error: %r" % (stats["last_exception"],))
		return


	def __generateBatteryTelemetryFileName(self):
		if (VERBOSE_MODE):
			print(" ~ Generating Battery Telemetry File Name ...")

		formatted_date = self.__getFormattedRtcDate()
		
		data_file_name = "Aux_Sensor_Unit_Battery_Telemetry_" + str(formatted_date) + ".csv"

		return data_file_name


	def __recordBatteryTelemetry(self, time):
		if (VERBOSE_MODE):
			print(" ~ Recording Battery Telemetry ...")
		
		read_batt_volts = self.__getBatteryTelemetry()

		if (VERBOSE_MODE):
			print(" ~ Read Battery Voltage is: " + str(read_batt_volts))

		actual_batt_volts = 1.0 * read_batt_volts
		batt_percent = 100.0

		#print(" ~ self.current_date is: " + str(self.current_date))

		tlm_str = "%s,%s,%1.2f,%1.2f" % (self.current_date, time, actual_batt_volts, batt_percent)
		#print(" ~ tlm_str is: " + str(tlm_str))

		self.BattFileIo.writeStrToFile(tlm_str)

		if (VERBOSE_MODE):
			print(" ~ Battery Telemetry is: " + str(tlm_str))

		return


	def __generateActionFileName(self):
		if (VERBOSE_MODE):
			print(" ~ Generating Action File Name ...")

		formatted_date = self.__getFormattedRtcDate()
		
		file_basename = "Experiment_Unit_Action_Log_"

		data_file_name = file_basename + str(formatted_date) + ".csv"

		return data_file_name


	def __logAction(self, time, action):
		if (VERBOSE_MODE):
			print(" ~ Logging Action ...")
		
		act_str = "%s,%s,%s" % (self.current_date, time, action)

		if (1):
			print(" ~ Action Logged is: " + str(act_str))

		self.ActFileIo.writeStrToFile(act_str)

		return


	def __startActionLogging(self):
		if (VERBOSE_MODE):
			print(" ~ Starting Action Logging ...")

		act_log_file_name = self.__generateActionFileName()
		self.ActFileIo.appendFileAndAddFileHeader(self.data_output_dir, act_log_file_name, ACTION_FILE_HEADER)

		if (1):
			print(" ~ Data file name is: " + str(act_log_file_name))

		return act_log_file_name

		return


	def __startBatteryTelemetryRecording(self):
		if (VERBOSE_MODE):
			print(" ~ Starting Battery Telemetry Recording ...")

		data_file_name = self.__generateBatteryTelemetryFileName()
		self.BattFileIo.appendFileAndAddFileHeader(self.data_output_dir, data_file_name, BATTERY_TELEMETRY_FILE_HEADER)

		if (1):
			print(" ~ Data file name is: " + str(data_file_name))

		return


	def __getVideoRecordSenseState(self):
		if (VERBOSE_MODE):
			print(" ~ Getting Video Record Sense State ...")
		# Since internal pullups are enabled, if the state is high, then the board is not plugged into the experiment enclosure
		
		sense_state = GPIO.input(REC_SENSE_INPUT_PIN)

		if (VERBOSE_MODE):
			print(" ~ Record Sense State is: %d" % sense_state)

		return sense_state


	def __getVideoRecordInputState(self):
		if (VERBOSE_MODE):
			print(" ~ Getting Video Record Input State ...")

		#print(" -> In __getVideoRecordInputState, rec_control_input_pin_enabled is: " + str(self.rec_control_input_pin_enabled))

		if (self.rec_control_input_pin_enabled):
			sw_state = GPIO.input(REC_CONTROL_INPUT_PIN)
		else:
			sw_state = self.__getVideoRecordSwitchState()

		return sw_state


	def __getDebouncedRecordSwitchState(self):
		# Returns the switch state that matches the current mode until a different reading
		# has held for SWITCH_DEBOUNCE_SEC, so a bouncing switch cannot start and stop an
		# experiment several times.
		if (self.current_mode == RECORD_MODE):
			current_mode_state = RECORD_STATE_SW_VALUE
		else:
			current_mode_state = STANDBY_STATE_SW_VALUE

		raw_state = self.__getVideoRecordInputState()
		now = time.monotonic()

		if (raw_state == current_mode_state):
			self.pending_switch_state = None
			return current_mode_state

		if (raw_state != self.pending_switch_state):
			# A new reading: start timing it
			self.pending_switch_state = raw_state
			self.pending_switch_since = now
			return current_mode_state

		if ((now - self.pending_switch_since) >= SWITCH_DEBOUNCE_SEC):
			self.pending_switch_state = None
			return raw_state

		return current_mode_state


	def __getVideoRecordSwitchState(self):
		if (VERBOSE_MODE):
			print(" ~ Getting Video Record Switch State ...")

		sw_state = GPIO.input(REC_SWITCH_INPUT_PIN)
		return sw_state


	def __setLedState(self, pin_num, state):
		if (VERBOSE_MODE):
			print(" ~ Setting LED State ...")

		GPIO.output(pin_num, state)
		return


	def startUnit(self):
		if (VERBOSE_MODE):
			print(" ~ Starting Unit ...")
		
		self.__runUnit()
		return


	def stopUnit(self):
		if (VERBOSE_MODE):
			print(" ~ Stopping Unit & Cleaning up ...")

		# Stop sampling first so the telemetry file is flushed and closed
		sampler_summary = self.__stopDataRecording()

		# Log to the action file that the unit is stopping
		if (hasattr(self, "current_date")):
			current_time = self.__getFormattedRtcTime(":")
			if (sampler_summary is not None):
				print(" ~ " + sampler_summary)
				self.__logAction(current_time, sampler_summary.replace(",", ";"))
			self.__logAction(current_time, "Stopping unit and cleaning up")

		# Stop recording, if recording (this also finalizes the video file)
		if (self.current_mode == RECORD_MODE):
			try:
				self.VH.stopRecording()
			except Exception as e:
				# On "systemctl stop", ffmpeg also gets SIGTERM and may already have closed the file
				print(" ~ WARNING: Exception while stopping video recording: %r" % (e,))
		
		# Close all files
		self.TlmFileIo.closeFile()
		self.BattFileIo.closeFile()
		self.ActFileIo.closeFile()
		return


	def blinkLedsError(self):
		if (VERBOSE_MODE):
			print(" ~ Blinking Error LEDs ...")

		# Log to the action file that the system encountered an error
		current_time = self.__getFormattedRtcTime(":")
		self.__logAction(current_time, "Unit encountered an error and start blinking Error LEDs")

		# Then stop the unit
		self.stopUnit()

		# Turn green LED off and red LED on
		while(1):
			self.__setLedState(GREEN_LED_PIN, LOW_VALUE)
			self.__setLedState(RED_LED_PIN, LOW_VALUE)
			time.sleep(1)
			self.__setLedState(GREEN_LED_PIN, HIGH_VALUE)
			self.__setLedState(RED_LED_PIN, HIGH_VALUE)
			time.sleep(1)


	def __runUnit(self):
		if (VERBOSE_MODE):
			print(" ~ Running Unit ...")
		
		# Initialize system
		self.__transitionToInitMode()

		# Then automatically transition into Standby mode
		self.__transitionToStandbyMode()

		# In Record mode, telemetry is sampled by the background sampler thread at SAMPLE_RATE_HZ.
		# This loop only handles the record switch and video rollover,
		# so slow work here (like starting the camera) no longer delays samples.
		mode_period_sec = 1.0 / MODE_UPDATE_RATE_HZ
		next_iteration_time = time.monotonic()
		while (1):
			self.__checkBackgroundThreads()
			self.__performModeIteration()
			self.__printSamplerStatsPeriodically()

			next_iteration_time += mode_period_sec
			delay = next_iteration_time - time.monotonic()
			if (delay > 0):
				time.sleep(delay)
			else:
				# Fell behind (e.g. while starting the camera); restart the schedule from now
				next_iteration_time = time.monotonic()
		
		return



	def __performModeIteration(self):
		if (VERBOSE_MODE):
			print(" ~ Performing Mode Iteration ...")

		# Update the Video Handler
		# Really only needs to be updated when in record mode

		if (self.current_mode == RECORD_MODE):
			# Get RTC Time
			current_time_struct = self.getRtcTimeStruct()

			self.VH.updateTimeStruct(current_time_struct)

		# Get the Record switch input state
		rec_sw_state = self.__getDebouncedRecordSwitchState()
		if ((self.current_mode == STANDBY_MODE) and (rec_sw_state == RECORD_STATE_SW_VALUE)):
			# Then transition to record mode
			current_time_struct = self.getRtcTimeStruct()
			self.__transitionToRecordMode(current_time_struct)
		elif ((self.current_mode == RECORD_MODE) and (rec_sw_state == STANDBY_STATE_SW_VALUE)):
			# Then transition to Standby mode
			self.__transitionToStandbyMode()
		else:
			if (VERBOSE_MODE):
				print(" ~ Current mode is: " + str(self.current_mode) + " and rec_sw_state is: " + str(rec_sw_state))

		return


	def __sampleTelemetry(self, sample_index, elapsed_sec):
		# Called by the PeriodicSampler thread once per sample slot.
		# Timestamp first, so it reflects when the sample was taken.
		sample_time = datetime.now()

		for attempt in range(MAX_SAMPLE_ATTEMPTS):
			try:
				bme280_values = self.__readBme280()
				bno055_values = self.__readBno055()
				battery_volts = self.__getBatteryTelemetry()
				break
			except Exception:
				if (attempt == MAX_SAMPLE_ATTEMPTS - 1):
					if (DISPLAY_WARNINGS):
						print(" ~ WARNING: No good Sensor TLM in %d attempts ..." % MAX_SAMPLE_ATTEMPTS)
					raise # Counted as a failed read by the sampler

		tlm_str = "%s,%s,%s,%s,%.3f,%.3f" % (formatDate(sample_time, "-"), formatTime(sample_time, ":"), bme280_values, bno055_values, elapsed_sec, battery_volts)

		if (VERBOSE_MODE):
			print("   tlm_str is: " + tlm_str)

		self.tlm_writer.writeLine(tlm_str)
		return


	def __readBme280(self):
		# Returns "temp,humidity,pressure,altitude".
		# The BME280 runs in normal (continuous) mode, so these reads return the latest
		# conversion immediately instead of triggering and waiting for a new one.
		temperature = self.bme280.temperature
		humidity = self.bme280.relative_humidity
		pressure = self.bme280.pressure
		# Same formula as the driver's altitude property, without reading the sensor again
		altitude = 44330.0 * (1.0 - math.pow(pressure / BME280_SEA_LEVEL_PRESSURE_HPA, 0.1903))

		return joinValues([round(temperature, 1), round(humidity, 1), round(pressure, 1), round(altitude, 1)])


	def __readBno055(self):
		# Returns "sys cal,quat(4),gyro cal,gyro(3),accel cal,accel(3),gravity(3),mag cal,mag(3)"
		if (USE_BNO055_BURST_READ):
			quat, gyro, accel, gravity, mag, cal_status = self.__readBno055Burst()
		else:
			quat, gyro, accel, gravity, mag, cal_status = self.__readBno055Properties()

		values = [cal_status[SENSOR_CAL_INDEX]]
		values += [round(x, 6) for x in quat]
		values += [cal_status[GYRO_CAL_INDEX]]
		values += [round(x, 6) for x in gyro]
		values += [cal_status[ACCEL_CAL_INDEX]]
		values += [round(x, 6) for x in accel]
		values += [round(x, 6) for x in gravity]
		values += [cal_status[MAG_CAL_INDEX]]
		values += [round(x, 3) for x in mag]

		return joinValues(values)


	def __readBno055Burst(self):
		# One 46 byte I2C read of registers 0x08-0x35 instead of ~12 separate transactions
		# (the driver re-reads the mode register before every property). All values also
		# come from the same sensor update, so they are consistent with each other.
		buf = self.bno055_burst_buffer
		with self.bno055.i2c_device as i2c:
			i2c.write_then_readinto(bytes([BNO055_BURST_START_REGISTER]), buf)

		raw = BNO055_BURST_STRUCT.unpack(buf)
		accel = tuple(v * BNO055_ACCEL_SCALE for v in raw[0:3])
		mag = tuple(v * BNO055_MAG_SCALE for v in raw[3:6])
		gyro = tuple(v * BNO055_GYRO_SCALE for v in raw[6:9])
		# raw[9:12] is euler, raw[16:19] is linear acceleration (not logged)
		quat = tuple(v * BNO055_QUAT_SCALE for v in raw[12:16])
		gravity = tuple(v * BNO055_ACCEL_SCALE for v in raw[19:22])
		calib = raw[23]
		cal_status = ((calib >> 6) & 0x03, (calib >> 4) & 0x03, (calib >> 2) & 0x03, calib & 0x03)

		return quat, gyro, accel, gravity, mag, cal_status


	def __readBno055Properties(self):
		return (self.bno055.quaternion, self.bno055.gyro, self.bno055.acceleration,
			self.bno055.gravity, self.bno055.magnetic, self.bno055.calibration_status)


	def __printBno055ReadComparison(self):
		# One-time startup check: print a burst read next to a driver read so they can be compared by eye
		try:
			print(" ~ BNO055 burst read:  " + joinValues(self.__readBno055Burst()))
			print(" ~ BNO055 driver read: " + joinValues(self.__readBno055Properties()))
		except Exception as e:
			print(" ~ WARNING: BNO055 read comparison failed: %r" % (e,))
		return


	def __startI2cDevices(self):
		if (VERBOSE_MODE):
			print(" ~ Starting I2C Devices ...")

		self.i2c = board.I2C()
		#self.rtc = adafruit_ds1307.DS1307(self.i2c)
		self.bme280 = adafruit_bme280.Adafruit_BME280_I2C(self.i2c) # Addr 0x77
		self.ads1113 = ADS.ADS1115(self.i2c, address=ADC_ADDRESS, gain=ADC_GAIN)
		self.bno055 = adafruit_bno055.BNO055_I2C(self.i2c)

		# Run the BME280 continuously. In the default (forced) mode every property read
		# triggers a new conversion and waits for it (~40 ms with 16x pressure oversampling),
		# and the old code did that 4 times per sample. With 0.5 ms standby a new
		# conversion completes about every 40 ms, so each 10 Hz sample gets fresh data.
		self.bme280.sea_level_pressure = BME280_SEA_LEVEL_PRESSURE_HPA
		self.bme280.mode = adafruit_bme280.MODE_NORMAL
		self.bme280.standby_period = adafruit_bme280.STANDBY_TC_0_5
		time.sleep(0.1) # Let the first continuous conversion complete

		# Run the ADS1115 continuously on the battery channel. Each read then just fetches the
		# latest conversion (one short I2C read) instead of starting a conversion and waiting
		# about 8 ms for it, so the battery can be read on every sample.
		self.ads1113.mode = ADS_Mode.CONTINUOUS
		self.battery_channel = AnalogIn(self.ads1113, BATTERY_ADC_PIN)
		self.battery_channel.voltage # The first read selects the channel and waits for its first conversion

		# The BNO055 driver already sets normal power mode and NDOF fusion mode, so this
		# no longer needs to be repeated for every sample.
		return


#	def syncRtcTime(self):
#		if (VERBOSE_MODE):
#			print(" ~ Syncing RTC time to current localtime using time ...")
#
#		# First initialize the system to start I2C devices, including the RTC
#		self.__initializeSystem()
#
#		t = time.localtime()
#		self.rtc.datetime = t
#		print(" ~ RTC time sycn'ed!")
#		return


	def getRtcTimeStruct(self):
		if (VERBOSE_MODE):
			print(" ~ Getting RTC Time Struct ...")
			print(" ~ Current time struct from RTC is: ")
		
		rtc_current_time_struct = datetime.now()

		if (VERBOSE_MODE):
			print(rtc_current_time_struct)

		return rtc_current_time_struct


	def __getFormattedRtcTime(self, delimeter="_", include_ms_field=True):
		if (VERBOSE_MODE):
			print(" ~ Getting Formatted RTC Time ...")

		# The Raspberry Pi time is set from the RTC at boot
		return formatTime(datetime.now(), delimeter, include_ms_field)


	def __getFormattedRtcDate(self, delimeter="_"):
		if (VERBOSE_MODE):
			print(" ~ Getting Formatted RTC Date ...")

		# The Raspberry Pi time is set from the RTC at boot
		return formatDate(datetime.now(), delimeter)


	def __getFormattedRtcDateAndTime(self):
		if (VERBOSE_MODE):
			print(" ~ Getting Formatted Current RTC Date and Time ...")

		now = datetime.now()
		formatted_date = formatDate(now, "_")
		formatted_time = formatTime(now, "_", False)
		formatted_date_time = formatted_date + "__" + formatted_time
		
		if (VERBOSE_MODE):
			print(" ~ Formatted Current Date Time is: " + str(formatted_date_time)) 

		return formatted_date_time


	def __getBatteryTelemetry(self):
		if (VERBOSE_MODE):
			print(" ~ Getting ADS1113 Battery Telemetry ...")

		adc_volts = self.battery_channel.voltage

		if (VERBOSE_MODE):
			print("   A0: " + str(adc_volts) + " V")
		
		# Undo the voltage divider to get the battery voltage
		return adc_volts / BATTERY_DIVIDER_RATIO


def handleStopSignal(signum, frame):
	# "systemctl stop" sends SIGTERM. Turning it into an exception lets the unit
	# flush telemetry and finalize the video file instead of being killed mid-write.
	raise ZeroGStopRequested()


# The Run Zero G Payload Experiment Program starts here --> X
print(" ~ Running Zero G Payload Experiment Unit ...\n")

signal.signal(signal.SIGTERM, handleStopSignal)
sys.setswitchinterval(PYTHON_THREAD_SWITCH_INTERVAL_SEC)

zgu = ZeroGUnit(True)

try:
	zgu.startUnit()

except KeyboardInterrupt:
	# Also covers ZeroGStopRequested (SIGTERM from "systemctl stop")
	print(" ~ A keyboard Interrupt or stop request was encountered, so exiting and cleaning up... ")
	zgu.stopUnit()

except:
	print(" ~ Houston we have a problem, so alerting the user ...")
	zgu.blinkLedsError()
else: 
	print(" ~ Congrats, everything worked great!")

#finally:

print("\n ~ Fini! \n")