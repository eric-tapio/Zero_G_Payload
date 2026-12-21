# Wow, all of these imports take a good amount of time
from picamera2 import Picamera2, Preview
from picamera2.encoders import H264Encoder
from picamera2.outputs import FfmpegOutput
import time
import os
import shutil
from os.path import join

VERBOSE_MODE = False

MAX_RECORD_DURATION_IN_SEC = 60 #300
VIDEO_EXT = ".mp4"
VIDEO_FRAME_RATE = 30
VIDEO_BITRATE = 15000000 # 15 Mbps; the Pi H.264 encoder tops out around 25 Mbps
LENS_POSITION = 15 # Manual focus at the closest lens position (to the camera)
BYTES_PER_MB = 1024 * 1024
LOW_FREE_SPACE_WARNING_MB = 2000  # Log a warning when a new video file starts with less free space than this
MIN_FREE_SPACE_TO_RECORD_MB = 500 # Do not start a new video file below this; telemetry keeps recording
NUM_SEC_IN_HR = 60 * 60
NUM_SEC_IN_MIN = 60

class VideoHandler():
	def __init__(self, video_output_dir, log_function=None):
		if (VERBOSE_MODE):
			print(" ~ Constructing Video Handler Object ...")

		self.save_to_dir = video_output_dir
		# Called with a message when a video file starts, or for a disk space warning
		self.log_function = log_function
		self.recording_in_progress = False
		self.video_filename = ""
		#self.max_record_duration_reached = False
		self.picamera_started = False  # Picamera2 object created and configured
		self.camera_running = False    # Camera streaming frames
		self.record_start_time = None
		self.current_time = None
		self.record_time_remaining = MAX_RECORD_DURATION_IN_SEC

	def print(self):
		if (VERBOSE_MODE):
			print(" ~ Printing Video Handler Object ...")
		print("   Save to Dir is: " + str(self.save_to_dir))
		print("   Recording in Progress is: " + str(self.recording_in_progress))
		print("   Video Filename is: " + str(self.save_to_dir))
		#print("   Max Record Duration Reached is: " + str(self.max_record_duration_reached))
		print("   Record Start Time is: " + str(self.record_start_time))
		print("   Current Time is: " + str(self.current_time))
		print("   Record Time Remaining is: " + str(self.record_time_remaining))


	def updateTimeStruct(self, time):
		if (VERBOSE_MODE):
			print(" ~ Updating Time ...")
		self.current_time = time

		# Determine the record time remaining
		self.__computeRecordTimeRemaining()

		return


	def startRecording(self, time):
		if (VERBOSE_MODE):
			print(" ~ Start Recording Video ...")
		
		self.current_time = time
		self.record_start_time = self.current_time

		# Construct the recording filename
		self.__constructVideoFilename()

		# Set the recording flag
		self.recording_in_progress = True
		
		# Start the camera
		if (self.__enoughFreeSpace()):
			self.__startCamera()
			self.__logFileStarted()
		else:
			self.recording_in_progress = False
 
		return


	def __log(self, message):
		if (self.log_function is not None):
			self.log_function(message)
		else:
			print(" ~ " + message)
		return


	def __logFileStarted(self):
		# Logged right after the encoder (and camera) start, so the next frame goes to this file.
		# The action log entry ties the file to the telemetry Elapsed Time clock to within about a frame.
		self.__log("Video file started: " + os.path.basename(self.video_filename))
		return


	def getFreeSpaceMb(self):
		return shutil.disk_usage(self.save_to_dir).free / BYTES_PER_MB


	def __enoughFreeSpace(self):
		free_mb = self.getFreeSpaceMb()
		minutes_left = free_mb * BYTES_PER_MB * 8.0 / VIDEO_BITRATE / 60.0
		if (free_mb < MIN_FREE_SPACE_TO_RECORD_MB):
			self.__log("ERROR: Only %.0f MB free on the SD card. Video is stopped; telemetry continues" % free_mb)
			return False
		if (free_mb < LOW_FREE_SPACE_WARNING_MB):
			self.__log("WARNING: Low free space on the SD card: %.0f MB (about %.0f minutes of video)" % (free_mb, minutes_left))
		return True
	

	def __constructVideoFilename(self):
		if (VERBOSE_MODE):
			print(" ~ Constructing Video Filename ...")
		
		#print(" -> self.record_start_time is: " + str(self.record_start_time))

		# Construct the video Filename from the self.record_start_time
		#filename = ("Experiment_Unit_Video_%d-%d-%d__%d-%02d-%02d%s" % (self.record_start_time.tm_year, self.record_start_time.tm_mon, self.record_start_time.tm_mday, self.record_start_time.tm_hour, self.record_start_time.tm_min, self.record_start_time.tm_sec, VIDEO_EXT))
		filename = ("Experiment_Unit_Video_%04d-%02d-%02d__%02d-%02d-%02d%s" % (self.record_start_time.year, self.record_start_time.month, self.record_start_time.day, self.record_start_time.hour, self.record_start_time.minute, self.record_start_time.second, VIDEO_EXT))

		#print(" ~ filename is: " + filename)

		self.video_filename = os.path.join(self.save_to_dir, filename)

		#print(" ~ self.video_filename is: " + self.video_filename)
		return


	def stopRecording(self):
		if (VERBOSE_MODE):
			print(" ~ Stop Recording Video ...")
		
		# Stop the camera
		self.__stopCamera()

		# Set the recording flag
		self.recording_in_progress = False

		self.record_time_remaining = MAX_RECORD_DURATION_IN_SEC

		return


	def __subtract(self, t1_struct, t0_struct):
		if (VERBOSE_MODE):
			print(" ~ Computing time structure difference in seconds ...")

		# datetime subtraction also works across midnight
		delta_in_sec = (t1_struct - t0_struct).total_seconds()

		#print(" ~ Delta in Sec is: " + str(delta_in_sec))

		return delta_in_sec


	def __computeRecordTimeRemaining(self):
		if (VERBOSE_MODE):
			print(" ~ Computing Record Time Remaining ...")

		if (self.recording_in_progress):
			recording_duration_in_sec = self.__subtract(self.current_time, self.record_start_time)
			
			if (recording_duration_in_sec >= MAX_RECORD_DURATION_IN_SEC):
				print(" ~ Maximum Set Recording Time Encountered. Starting new video ...")
				# Switch to a new file without stopping the camera, which keeps the gap between files short
				self.__rolloverRecording(self.current_time)
			else:
				# Compute the time remaining
				self.record_time_remaining = MAX_RECORD_DURATION_IN_SEC - recording_duration_in_sec
				
			#print(" ~ self.record_time_remaining is: " + str(self.record_time_remaining))

		# The else statement below is optional code:
		#else:
			#print(" ~ Camera has not been started yet.  Ignoring Compute cmd.")

		return


	def getRecordTimeRemaining(self):
		if (VERBOSE_MODE):
			print(" ~ Getting Record Time Remaining ...")

		return self.record_time_remaining 


	def __rolloverRecording(self, time):
		if (VERBOSE_MODE):
			print(" ~ Rolling Over to a New Video File ...")

		# Finish the current file
		self.picam2.stop_encoder()

		if not (self.__enoughFreeSpace()):
			self.recording_in_progress = False
			self.__stopCamera()
			return

		# Start the next file from the same running camera
		self.current_time = time
		self.record_start_time = self.current_time
		self.record_time_remaining = MAX_RECORD_DURATION_IN_SEC
		self.__constructVideoFilename()
		self.__startEncoder()
		self.__logFileStarted()

		return


	def __startEncoder(self):
		# A new encoder starts each file on a key frame
		encoder = H264Encoder(bitrate=VIDEO_BITRATE)
		video_output = FfmpegOutput(self.video_filename)
		self.picam2.start_encoder(encoder, video_output)
		return


	def __startCamera(self):
		if (VERBOSE_MODE):
			print(" ~ Starting Camera ...")
		
		if not(self.picamera_started):
			self.picam2 = Picamera2()
			self.picamera_started = True

			config = self.picam2.create_video_configuration()
			self.picam2.configure(config)

			#self.picam2.start_preview(Preview.QTGL)

			# Set camera to manual focus and the desired framerate
			self.picam2.set_controls({"AfMode": 0, "LensPosition": LENS_POSITION, "FrameRate": VIDEO_FRAME_RATE})

		# Same order as Picamera2.start_recording(): encoder first, then the camera
		self.__startEncoder()
		if not(self.camera_running):
			self.picam2.start()
			self.camera_running = True
	
		return


	def __stopCamera(self):
		if (VERBOSE_MODE):
			print(" ~ Stopping Camera ...")
		
		if (self.camera_running):
			# Stops the camera and the encoder, which finalizes the video file
			self.camera_running = False
			self.picam2.stop_recording()
			
			if (VERBOSE_MODE):
				print(" ~ Recording Finished ...")
		
		return
