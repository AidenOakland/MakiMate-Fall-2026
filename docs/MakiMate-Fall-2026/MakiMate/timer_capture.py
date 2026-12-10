#!/usr/bin/env python3
"""
timer_capture.py
Standalone Camera Module 3 + Turntable Motor controller for MakiMate Food ID.
Uses /usr/local/bin/rpicam-still (libcamera v0.7.2 PiSP) on Ubuntu 24.04 (Pi 5).
"""

import base64
import shutil
import subprocess
import time
from pathlib import Path
import cv2
import numpy as np
from gpiozero import OutputDevice

# --- Hardware & Vision Configuration ---
MOTOR_GPIO_PIN = 17               # Single GPIO signal pin (BCM numbering)
B64_OUTPUT_PATH = Path("/tmp/turntable_b64.txt")
DEBUG_JPG_PATH = Path("/tmp/turntable_latest.jpg")

FRAME_SIZE = (1280, 720)          # High enough for small packaging text
PRESENCE_DIFF_THRESH = 28.0       # Mean pixel diff from empty turntable to trigger presence
SETTLE_MOTION_THRESH = 4.0        # Frame-to-frame diff below this = hand has left frame
SETTLE_DURATION_SEC = 1.5         # Must remain still for 1.5s before starting motor/LLM
REMOVAL_CONFIRM_SEC = 1.5         # Empty baseline match duration to confirm food removed


class TurntableMotor:
    """Wrapper for turntable motor GPIO control (single-pin HIGH/LOW stub)."""

    def __init__(self, pin: int = MOTOR_GPIO_PIN):
        self.pin_num = pin
        self.is_running = False
        try:
            self.device = OutputDevice(pin, active_high=True, initial_value=False)
        except Exception as e:
            print(f"[MOTOR WARN] Could not initialize GPIO {pin} ({e}). Running in dry-run mode.")
            self.device = None

    def start(self):
        if not self.is_running:
            if self.device:
                self.device.on()
            self.is_running = True
            print(f"[MOTOR] GPIO {self.pin_num} -> HIGH (Turntable ON)")

    def stop(self):
        if self.is_running:
            if self.device:
                self.device.off()
            self.is_running = False
            print(f"[MOTOR] GPIO {self.pin_num} -> LOW (Turntable OFF)")

    def cleanup(self):
        self.stop()
        if self.device:
            self.device.close()


class RpicamStillCapture:
    """Grabs autofocused frames via /usr/local/bin/rpicam-still."""

    def __init__(self, width: int = 1280, height: int = 720):
        self.width = width
        self.height = height
        self.rpicam_bin = shutil.which("rpicam-still") or "/usr/local/bin/rpicam-still"
        if not Path(self.rpicam_bin).exists():
            raise RuntimeError(f"rpicam-still not found at {self.rpicam_bin}")
        print(f"[CAM] Using backend: {self.rpicam_bin}")

    def read(self) -> np.ndarray:
        cmd = [
            self.rpicam_bin,
            "-n",
            "-t", "400",
            "--autofocus-mode", "continuous",
            "--width", str(self.width),
            "--height", str(self.height),
            "-o", str(DEBUG_JPG_PATH),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        frame = cv2.imread(str(DEBUG_JPG_PATH))
        if frame is None:
            raise RuntimeError("Failed to read captured JPEG from rpicam-still.")
        return frame


class TurntableCapture:
    """Continuous Camera Module 3 monitor with empty-baseline item detection."""

    def __init__(self, motor_pin: int = MOTOR_GPIO_PIN):
        self.motor = TurntableMotor(motor_pin)
        self.cam = RpicamStillCapture(width=FRAME_SIZE[0], height=FRAME_SIZE[1])
        time.sleep(0.5)

        self.baseline_gray = None
        self.prev_gray = None
        self.item_present = False
        self.scan_ready = False
        self.settle_start = None
        self.empty_start = None

    def _grab_frames(self):
        """Returns (full_res_bgr, downscaled_blurred_gray)."""
        frame = self.cam.read()
        small = cv2.resize(frame, (320, 180))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)
        return frame, gray

    def calibrate_empty_turntable(self):
        """Captures the reference empty turntable state."""
        self.motor.stop()
        _, gray = self._grab_frames()
        self.baseline_gray = gray
        self.prev_gray = gray
        self.item_present = False
        self.scan_ready = False
        self.settle_start = None
        self.empty_start = None
        print("[CAM] Empty turntable baseline calibrated.")

    def update_state(self) -> bool:
        """
        Polls continuous frames to check if an item is placed and settled.
        Returns True when item is present, settled, and motor is active (ready for LLM).
        """
        if self.baseline_gray is None:
            self.calibrate_empty_turntable()

        _, gray = self._grab_frames()
        diff_from_empty = float(np.mean(cv2.absdiff(self.baseline_gray, gray)))
        frame_motion = float(np.mean(cv2.absdiff(self.prev_gray, gray)))
        self.prev_gray = gray
        now = time.monotonic()

        # Case 1: Frame matches empty turntable -> reset if item was removed
        if diff_from_empty < PRESENCE_DIFF_THRESH:
            self.settle_start = None
            if self.item_present or self.scan_ready:
                if self.empty_start is None:
                    self.empty_start = now
                elif (now - self.empty_start) >= REMOVAL_CONFIRM_SEC:
                    print("[CAM] Turntable empty again. Stopping scan.")
                    self.item_present = False
                    self.scan_ready = False
                    self.motor.stop()
            return False

        # Case 2: Object is on the turntable
        self.empty_start = None
        if not self.item_present:
            self.item_present = True
            print(f"[CAM] Object detected on turntable (diff={diff_from_empty:.1f}). Waiting for hand to clear...")

        if self.scan_ready:
            return True

        if frame_motion < SETTLE_MOTION_THRESH:
            if self.settle_start is None:
                self.settle_start = now
            elif (now - self.settle_start) >= SETTLE_DURATION_SEC:
                print("[CAM] Placement settled! Starting motor and LLM capture.")
                self.scan_ready = True
                self.motor.start()
                return True
        else:
            self.settle_start = None

        return False

    def capture_base64_frame(self) -> str:
        """Captures a JPEG, writes Base64 to B64_OUTPUT_PATH, and returns the Base64 string."""
        frame, _ = self._grab_frames()
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if not ok:
            raise RuntimeError("Failed to JPEG-encode Camera Module 3 frame.")

        jpg_bytes = buf.tobytes()
        DEBUG_JPG_PATH.write_bytes(jpg_bytes)

        b64_str = base64.b64encode(jpg_bytes).decode("ascii")
        B64_OUTPUT_PATH.write_text(b64_str, encoding="ascii")
        return b64_str

    def stop_scanning(self):
        """Called by LLM_Bridge once food instructions are successfully extracted."""
        self.motor.stop()
        self.scan_ready = False

    def close(self):
        self.motor.cleanup()


if __name__ == "__main__":
    print("=== Standalone Turntable Camera + Motor Test ===")
    scanner = TurntableCapture(motor_pin=MOTOR_GPIO_PIN)
    scanner.calibrate_empty_turntable()
    last_capture = 0.0

    try:
        while True:
            ready = scanner.update_state()
            if ready and (time.monotonic() - last_capture) >= 3.0:
                b64 = scanner.capture_base64_frame()
                last_capture = time.monotonic()
                print(f"[CAPTURE] Saved {B64_OUTPUT_PATH} ({len(b64)} chars) | Image: {DEBUG_JPG_PATH}")
            time.sleep(0.15)
    except KeyboardInterrupt:
        print("\n[TEST] Exiting standalone test.")
    finally:
        scanner.close()