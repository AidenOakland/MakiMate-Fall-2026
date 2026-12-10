#!/usr/bin/env python3
"""
turntable_capture.py
MakiMate Turntable Food Identification Module (Phase 1 - Integrated Microwave & Cooldown Edition).
- Persistent rpicam-vid MJPEG stream with continuous fast PDAF autofocus
- Downscales LLM frames to 640x360 for fast Vision LLM inference over Tailscale
- Extracts 'prep_steps', 'target_sec', 'cooldown_sec', and 'post_cook_steps'
- Empty-baseline object presence & hand-settle detection
- GPIO 17 motor control (HIGH while scanning, LOW once instructions are found)
"""

import base64
import json
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
import os
os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
import cv2
import numpy as np
from gpiozero import OutputDevice

# --- Tailscale / Ollama Vision LLM Configuration ---
OLLAMA_URL = "http://100.124.123.50:11434/api/generate"
MODEL_NAME = "qwen3-vl:8b-instruct"
LLM_QUERY_INTERVAL_SEC = 0.9   # Brief settle after motor stops so continuous AF locks sharp
LLM_HTTP_TIMEOUT_SEC = 90.0
LLM_SEND_SIZE = (640, 360)     # Downscaled size for fast Tailscale upload & vision encoding

FOOD_PROMPT = """You are performing strict OCR on a food package. Do NOT guess or use outside knowledge of this brand.
If the microwave instructions are blurry, angled, upside down, glare-covered, or any digit is not 100% sharp and legible, you MUST reply ONLY with: {"found": false}

Read ONLY the MICROWAVE cooking instructions printed on the package (ignore Oven, Toaster Oven, and Air Fryer instructions).
If multiple serving sizes are listed, choose ONLY the 1-serving / smallest-portion microwave option.

Extract:
1. "food_name": short name of the food item.
2. "verbatim_text": word-for-word transcription of the microwave cooking time line printed on the box (do NOT invent or estimate numbers not clearly visible).
3. "target_sec": microwave cooking time in seconds for 1 serving ONLY (integer). If a range is printed (e.g. 1:00-1:15), use the FIRST / LOWER number (e.g. 60).
4. "cooldown_sec": standing/cooling time in seconds required AFTER microwaving (integer, e.g. 60 for 1 minute, 120 for 2 minutes, or 0 if none stated).
5. "prep_steps": short single-action steps done BEFORE putting the food into the microwave (removing metal foil/lids, venting film, placing 1 serving on a microwave-safe plate, adding exact water). Do NOT include putting it in the microwave or pressing start.
6. "post_cook_steps": short single-action steps done AFTER cooling (using an oven mitt or towel, stirring, removing film carefully away from face).

Reply ONLY with valid JSON:
- If readable: {"found": true, "food_name": "<food name>", "verbatim_text": "<exact text from box>", "target_sec": <int>, "cooldown_sec": <int>, "prep_steps": ["<step 1>"], "post_cook_steps": ["<step 1>"]}
- Otherwise: {"found": false}"""

# --- Hardware & Vision Configuration ---
MOTOR_GPIO_PINS = (17, 18, 27, 22)   # IN1, IN2, IN3, IN4
MOTOR_STEP_DELAY = 0.0026             # Fast, smooth 90° turn (~2.0 seconds per side)
MOTOR_CLOCKWISE = True               # Flip to False to reverse turntable direction
STEPS_PER_REV = 4096                  # 28BYJ-48 half-step full 360° rotation
STEP_ANGLE_DEG = 45.0                 # Rotate 30° between stationary captures (~341 half-steps)

B64_OUTPUT_PATH = Path("/tmp/turntable_b64.txt")
DEBUG_JPG_PATH = Path("/tmp/turntable_latest.jpg")

FRAME_SIZE = (1280, 720)
PRESENCE_DIFF_THRESH = 28.0
SETTLE_MOTION_THRESH = 4.0
SETTLE_DURATION_SEC = 1.5
REMOVAL_CONFIRM_SEC = 1.5

HALF_STEP_SEQ = (
    (1, 0, 0, 0),
    (1, 1, 0, 0),
    (0, 1, 0, 0),
    (0, 1, 1, 0),
    (0, 0, 1, 0),
    (0, 0, 1, 1),
    (0, 0, 0, 1),
    (1, 0, 0, 1),
)

class TurntableMotor:
    """Wrapper for 4-pin ULN2003 stepper motor control (IN1-IN4)."""

    def __init__(
        self,
        pins: tuple[int, int, int, int] = MOTOR_GPIO_PINS,
        step_delay: float = MOTOR_STEP_DELAY,
        clockwise: bool = MOTOR_CLOCKWISE,
    ):
        self.pins = pins
        self.step_delay = step_delay
        self.clockwise = clockwise
        self.is_running = False
        self._steps_remaining = 0
        self._step_lock = threading.Lock()
        self._alive = True
        self._step_idx = 0
        self.devices: list[OutputDevice] = []

        try:
            self.devices = [OutputDevice(p, active_high=True, initial_value=False) for p in pins]
            self._thread = threading.Thread(target=self._spin_loop, daemon=True)
            self._thread.start()
        except Exception as e:
            print(f"[MOTOR WARN] Could not initialize GPIO pins {pins} ({e}). Running in dry-run mode.")
            self.devices = []

    def _deenergize_coils(self):
        for dev in self.devices:
            dev.off()

    def _spin_loop(self):
        seq_len = len(HALF_STEP_SEQ)
        was_stepping = False
        while self._alive:
            with self._step_lock:
                should_step = self.is_running or (self._steps_remaining > 0)
                if self._steps_remaining > 0:
                    self._steps_remaining -= 1

            if not should_step or not self.devices:
                if was_stepping:
                    self._deenergize_coils()
                    was_stepping = False
                time.sleep(0.015)
                continue

            was_stepping = True
            pattern = HALF_STEP_SEQ[self._step_idx]
            for dev, val in zip(self.devices, pattern):
                if val:
                    dev.on()
                else:
                    dev.off()

            step_dir = 1 if self.clockwise else -1
            self._step_idx = (self._step_idx + step_dir) % seq_len
            time.sleep(self.step_delay)

    def step_degrees(self, degrees: float = STEP_ANGLE_DEG):
        steps = max(1, round((degrees / 360.0) * STEPS_PER_REV))
        with self._step_lock:
            self._steps_remaining = steps
        print(f"[MOTOR] Stepping {degrees:.0f}° ({steps} half-steps)...")

    def is_stepping(self) -> bool:
        with self._step_lock:
            return self.is_running or (self._steps_remaining > 0)

    def start(self):
        with self._step_lock:
            self.is_running = True
        print(f"[MOTOR] GPIO {self.pins} -> STEPPING (Turntable ON)")

    def trigger_autofocus(self):
        """Triggers one single-shot PDAF sweep via SIGUSR1 and locks the lens."""
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGUSR1)
            except ProcessLookupError:
                pass

    def stop(self):
        with self._step_lock:
            self.is_running = False
            self._steps_remaining = 0
        time.sleep(self.step_delay * 2)
        self._deenergize_coils()
        print(f"[MOTOR] GPIO {self.pins} -> OFF (Turntable OFF)")

    def cleanup(self):
        self.is_running = False
        self._alive = False
        time.sleep(0.03)
        self._deenergize_coils()
        for dev in self.devices:
            dev.close()


class RpicamContinuousStream:
    """Persistent rpicam-vid MJPEG stream with continuous fast autofocus."""

    def __init__(self, width: int = 1280, height: int = 720):
        self.width = width
        self.height = height
        self.rpicam_vid = shutil.which("rpicam-vid") or "/usr/local/bin/rpicam-vid"
        if not Path(self.rpicam_vid).exists():
            raise RuntimeError(f"rpicam-vid not found at {self.rpicam_vid}")

        self._lock = threading.Lock()
        self._latest_jpeg = None
        self._running = True

        cmd = [
            self.rpicam_vid,
            "-t", "0",
            "-n",
            "--codec", "mjpeg",
            "--autofocus-mode", "continuous",
            "--autofocus-range", "full",
            "--autofocus-window", "1920,1037,768,518",
            "--autofocus-speed", "fast",
            "--width", str(self.width),
            "--height", str(self.height),
            "--framerate", "30",
            "-o", "-",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self._thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._thread.start()
        print(f"[CAM] Started continuous AF stream: {self.rpicam_vid}")

    def _reader_loop(self):
        """Parses MJPEG SOI/EOI markers from rpicam-vid stdout."""
        buf = bytearray()
        while self._running and self.proc.poll() is None:
            chunk = self.proc.stdout.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start != -1 else -1
                if start != -1 and end != -1:
                    jpg = bytes(buf[start : end + 2])
                    del buf[: end + 2]
                    with self._lock:
                        self._latest_jpeg = jpg
                else:
                    if start > 0:
                        del buf[:start]
                    break

    def read(self) -> np.ndarray:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self._lock:
                jpg = self._latest_jpeg
            if jpg is not None:
                arr = np.frombuffer(jpg, dtype=np.uint8)
                frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if frame is not None:
                    return frame
            time.sleep(0.02)
        raise RuntimeError("Timed out waiting for MJPEG frame from rpicam-vid.")

    def trigger_autofocus(self):
        """Triggers one single-shot PDAF sweep via SIGUSR1 and locks the lens."""
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGUSR1)
            except ProcessLookupError:
                pass

    def stop(self):
        self._running = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class TurntableCapture:
    """Continuous Camera Module 3 monitor with empty-baseline item detection."""

    def __init__(self, motor_pins: tuple[int, int, int, int] = MOTOR_GPIO_PINS, show_preview: bool = False):
        self.motor = TurntableMotor(motor_pins)
        self.cam = RpicamContinuousStream(width=FRAME_SIZE[0], height=FRAME_SIZE[1])
        self.show_preview = show_preview
        time.sleep(1.0)

        self.baseline_gray = None
        self.prev_gray = None
        self.latest_frame = None
        self.item_present = False
        self.scan_ready = False
        self.scan_complete = False
        self.settle_start = None
        self.empty_start = None
        self.last_diff = 0.0
        self.last_motion = 0.0

    def _grab_frames(self):
        frame = self.cam.read()
        self.latest_frame = frame
        small = cv2.resize(frame, (320, 180))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)
        return frame, gray

    def calibrate_empty_turntable(self):
        self.motor.stop()
        _, gray = self._grab_frames()
        self.baseline_gray = gray
        self.prev_gray = gray
        self.item_present = False
        self.scan_ready = False
        self.scan_complete = False
        self.settle_start = None
        self.empty_start = None
        print("[CAM] Empty turntable baseline calibrated.")

    def render_preview(self) -> str:
        """Renders live preview; returns 'continue', 'quit', or 'skip'."""
        if not self.show_preview or self.latest_frame is None:
            return "continue"

        preview = cv2.resize(self.latest_frame, (854, 480))
        if self.scan_complete:
            status_text = "STATUS: DONE - STEPS EXTRACTED"
            color = (255, 200, 0)
        elif self.scan_ready:
            status_text = f"STATUS: SCANNING ({STEP_ANGLE_DEG:.0f} deg STEP-CAPTURE)"
            color = (0, 255, 0)
        elif self.item_present:
            status_text = "STATUS: OBJECT DETECTED - SETTLING..."
            color = (0, 215, 255)
        else:
            status_text = "STATUS: PLACE FOOD ON TURNTABLE"
            color = (200, 200, 200)

        cv2.rectangle(preview, (10, 10), (620, 95), (20, 20, 20), -1)
        cv2.putText(preview, status_text, (20, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.72, color, 2)
        cv2.putText(
            preview,
            f"Diff: {self.last_diff:.1f} (thresh {PRESENCE_DIFF_THRESH}) | Motion: {self.last_motion:.1f} | [C]al [S]kip [Q]uit",
            (20, 78),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.50,
            (255, 255, 255),
            1,
        )
        preview = cv2.resize(preview, (640, 360), interpolation=cv2.INTER_AREA)
        win_name = "MakiMate Phase 1: Turntable Food ID"
        if not getattr(self, "_win_placed", False):
            cv2.namedWindow(win_name, cv2.WINDOW_AUTOSIZE)
            cv2.imshow(win_name, preview)
            cv2.moveWindow(win_name, 1250, 320)
            self._win_placed = True
        else:
            cv2.imshow(win_name, preview)
        key = cv2.waitKey(1) & 0xFF
        if key == ord("q"):
            return "quit"
        if key == ord("s"):
            return "skip"
        if key == ord("c"):
            self.calibrate_empty_turntable()
        return "continue"

    def update_state(self) -> bool:
        if self.baseline_gray is None:
            self.calibrate_empty_turntable()

        _, gray = self._grab_frames()
        diff_from_empty = float(np.mean(cv2.absdiff(self.baseline_gray, gray)))
        frame_motion = float(np.mean(cv2.absdiff(self.prev_gray, gray)))
        self.last_diff = diff_from_empty
        self.last_motion = frame_motion
        self.prev_gray = gray
        now = time.monotonic()

        if diff_from_empty < PRESENCE_DIFF_THRESH:
            self.settle_start = None
            if self.item_present or self.scan_ready or self.scan_complete:
                if self.empty_start is None:
                    self.empty_start = now
                elif (now - self.empty_start) >= REMOVAL_CONFIRM_SEC:
                    print("[CAM] Turntable empty again. Ready for item.")
                    self.item_present = False
                    self.scan_ready = False
                    self.scan_complete = False
                    self.motor.stop()
            return False

        self.empty_start = None
        if self.scan_complete:
            return False

        if not self.item_present:
            self.item_present = True
            print(f"[CAM] Object detected on turntable (diff={diff_from_empty:.1f}). Waiting for hand to clear...")

        if self.scan_ready:
            return True

        if frame_motion < SETTLE_MOTION_THRESH:
            if self.settle_start is None:
                self.settle_start = now
            elif (now - self.settle_start) >= SETTLE_DURATION_SEC:
                print(f"[CAM] Placement settled! Locking single-shot AF and stepping {STEP_ANGLE_DEG:.0f} deg per miss.")
                self.scan_ready = True
                return True
        else:
            self.settle_start = None

        return False

    def capture_base64_frame(self) -> str:
        frame, _ = self._grab_frames()

        resized = cv2.resize(frame, LLM_SEND_SIZE, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not ok:
            raise RuntimeError("Failed to JPEG-encode Camera Module 3 frame.")

        jpg_bytes = buf.tobytes()
        DEBUG_JPG_PATH.write_bytes(jpg_bytes)

        b64_str = base64.b64encode(jpg_bytes).decode("ascii")
        B64_OUTPUT_PATH.write_text(b64_str, encoding="ascii")
        return b64_str

    def stop_scanning(self):
        self.motor.stop()
        self.scan_ready = False
        self.scan_complete = True

    def close(self):
        self.motor.cleanup()
        self.cam.stop()
        if self.show_preview:
            cv2.destroyAllWindows()


def _extract_json_object(raw_text: str) -> dict:
    """Extracts the first JSON object {...} from raw LLM text, stripping <think> and markdown fences."""
    cleaned = raw_text.strip()
    if not cleaned:
        raise ValueError("LLM returned an empty response string.")

    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not match:
        raise ValueError(f"No JSON object found in LLM output: {cleaned[:160]!r}")

    return json.loads(match.group(0))


def _extract_times_from_verbatim(text: str) -> list[int]:
    """Parses explicit M:SS or N-second/minute durations from verbatim_text."""
    if not text:
        return []
    times = []
    for m, s in re.findall(r"\b(\d{1,2}):(\d{2})\b", text):
        times.append(int(m) * 60 + int(s))
    if not times:
        for val in re.findall(r"\b(\d+)\s*(?:seconds?|secs?)\b", text, flags=re.IGNORECASE):
            times.append(int(val))
        for val in re.findall(r"\b(\d+)\s*(?:minutes?|mins?)\b", text, flags=re.IGNORECASE):
            times.append(int(val) * 60)
    return times


def _infer_cooldown_seconds(steps: list[str]) -> int:
    """Fallback parser to detect cooldown duration (in seconds) from step text if LLM omits cooldown_sec."""
    for s in steps:
        sl = s.lower()
        if any(k in sl for k in ("wait", "stand", "cool")):
            m_min = re.search(r"(\d+)\s*(?:minute|min)", sl)
            if m_min:
                return int(m_min.group(1)) * 60
            m_sec = re.search(r"(\d+)\s*(?:second|sec)", sl)
            if m_sec:
                return int(m_sec.group(1))
    return 0


def query_food_llm(b64_image: str, ollama_url: str = OLLAMA_URL, model_name: str = MODEL_NAME) -> dict:
    """Sends a single Base64 JPEG frame to qwen3-vl and returns parsed JSON."""
    payload = {
        "model": model_name,
        "prompt": f"{FOOD_PROMPT}",
        "images": [b64_image],
        "format": "json",
        "stream": False,
        "keep_alive": "30m",
        "think": False,
        "options": {
            "num_predict": 512,
            "num_ctx": 4096,
            "temperature": 0.0,
        },
    }

    req = urllib.request.Request(
        ollama_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=LLM_HTTP_TIMEOUT_SEC) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_detail = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {e.code}: {err_detail}") from e

    elapsed = time.perf_counter() - t0
    print(f"[FOOD LLM] Response received in {elapsed:.2f}s")

    if "error" in body:
        raise RuntimeError(f"Ollama server error: {body['error']}")

    content = body.get("response", "")
    if not content.strip() and body.get("thinking"):
        content = body["thinking"]

    return _extract_json_object(content)


def scan_food_on_turntable(
    ollama_url: str = OLLAMA_URL,
    model_name: str = MODEL_NAME,
    show_preview: bool = True,
) -> dict | None:
    """
    Runs Phase 1 turntable food scan until cooking instructions and target_sec are extracted.
    Returns {"food_name": str, "target_sec": int, "cooldown_sec": int, "prep_steps": list[str], "post_cook_steps": list[str]}.
    """
    print("\n=== PHASE 1: Turntable Food Identification ===")
    print("Place packaged food on the turntable. (Preview keys: C=recalibrate, S=skip to default time, Q=quit)\n")

    scanner = TurntableCapture(motor_pins=MOTOR_GPIO_PINS, show_preview=show_preview)
    scanner.calibrate_empty_turntable()
    last_query = 0.0
    was_stepping = False
    motor_stopped_at = 0.0
    AF_SETTLE_SEC = 0.55   # Single-shot SIGUSR1 PDAF sweep locks in ~0.4-0.5s with zero hunting
    llm_in_flight = False
    llm_box: dict = {"result": None, "error": None, "done": False}

    def _llm_worker(b64_frame: str):
        try:
            llm_box["result"] = query_food_llm(b64_frame, ollama_url=ollama_url, model_name=model_name)
            llm_box["error"] = None
        except Exception as exc:
            llm_box["result"] = None
            llm_box["error"] = exc
        finally:
            llm_box["done"] = True

    try:
        while True:
            ready = scanner.update_state()
            action = scanner.render_preview()
            if action == "quit":
                raise KeyboardInterrupt
            if action == "skip":
                print("[PHASE 1] Skipped by user — using default target cook time.")
                return None

            if llm_in_flight and llm_box["done"]:
                llm_in_flight = False
                last_query = time.monotonic()

                if llm_box["error"] is not None:
                    print(f"[FOOD LLM ERROR] {llm_box['error']}")
                else:
                    result = llm_box["result"] or {}
                    print(f"[FOOD LLM] Raw response: {result}")

                    if result.get("found") and result.get("target_sec"):
                        target_sec = int(result["target_sec"])
                        verbatim_text = str(result.get("verbatim_text", "")).strip()
                        parsed_times = _extract_times_from_verbatim(verbatim_text)
                        if parsed_times and target_sec not in parsed_times:
                            print(f"[FOOD LLM] Correcting target_sec {target_sec}s -> {parsed_times[0]}s from verbatim_text={verbatim_text!r}")
                            target_sec = parsed_times[0]
                        elif not parsed_times and verbatim_text:
                            print(f"[FOOD LLM] Rejecting unverified target_sec={target_sec}s (no explicit time in verbatim_text={verbatim_text!r})")
                            continue
                        food_name = str(result.get("food_name", "your food")).strip()

                        raw_prep = result.get("prep_steps") or result.get("steps") or []
                        if isinstance(raw_prep, list):
                            prep_steps = [str(s).strip() for s in raw_prep if str(s).strip()]
                        else:
                            prep_steps = [s.strip() for s in str(raw_prep).split(".") if s.strip()]

                        raw_post = result.get("post_cook_steps") or []
                        if isinstance(raw_post, list):
                            post_cook_steps = [str(s).strip() for s in raw_post if str(s).strip()]
                        else:
                            post_cook_steps = [s.strip() for s in str(raw_post).split(".") if s.strip()]

                        cooldown_sec = int(result.get("cooldown_sec") or 0)
                        if cooldown_sec == 0:
                            cooldown_sec = _infer_cooldown_seconds(prep_steps + post_cook_steps)

                        print("\n==========================================")
                        print(f"[PHASE 1 COMPLETE] Food: {food_name}")
                        print(f"[PHASE 1 COMPLETE] Target Cook Time: {target_sec}s ({target_sec // 60:02d}:{target_sec % 60:02d})")
                        print(f"[PHASE 1 COMPLETE] Cooldown Time:    {cooldown_sec}s ({cooldown_sec // 60:02d}:{cooldown_sec % 60:02d})")
                        print("  Prep Steps (Before Microwave):")
                        for idx, step in enumerate(prep_steps, 1):
                            print(f"    {idx}. {step}")
                        if post_cook_steps:
                            print("  Post-Cook Steps (After Cooldown):")
                            for idx, step in enumerate(post_cook_steps, 1):
                                print(f"    {idx}. {step}")
                        print("==========================================\n")

                        scanner.stop_scanning()
                        return {
                            "food_name": food_name,
                            "target_sec": target_sec,
                            "cooldown_sec": cooldown_sec,
                            "prep_steps": prep_steps,
                            "post_cook_steps": post_cook_steps,
                        }

            stepping_now = scanner.motor.is_stepping()
            if was_stepping and not stepping_now:
                motor_stopped_at = time.monotonic()
            was_stepping = stepping_now

            now_mono = time.monotonic()
            if (
                ready
                and not llm_in_flight
                and not stepping_now
                and (now_mono - motor_stopped_at) >= AF_SETTLE_SEC
                and (now_mono - last_query) >= LLM_QUERY_INTERVAL_SEC
            ):
                b64 = scanner.capture_base64_frame()
                scanner.motor.step_degrees(STEP_ANGLE_DEG)
                llm_box = {"result": None, "error": None, "done": False}
                llm_in_flight = True
                print(
                    f"[FOOD LLM] Captured frame -> stepping {STEP_ANGLE_DEG:.0f}° & querying {model_name}...\n"
                    f"  Size: {len(b64)} chars"
                )
                threading.Thread(target=_llm_worker, args=(b64,), daemon=True).start()

            time.sleep(0.03)
    finally:
        scanner.close()


if __name__ == "__main__":
    try:
        data = scan_food_on_turntable(show_preview=True)
        print(f"[STANDALONE RESULT] {data}")
    except KeyboardInterrupt:
        print("\n[EXIT] Stopped by user.")