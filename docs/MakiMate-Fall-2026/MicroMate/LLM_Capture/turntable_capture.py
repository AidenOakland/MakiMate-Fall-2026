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
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
import cv2
import numpy as np
from gpiozero import OutputDevice

# --- Tailscale / Ollama Vision LLM Configuration ---
OLLAMA_URL = "http://100.124.123.50:11434/api/generate"
MODEL_NAME = "qwen3-vl"
LLM_QUERY_INTERVAL_SEC = 5.0
LLM_HTTP_TIMEOUT_SEC = 90.0
LLM_SEND_SIZE = (640, 360)     # Downscaled size for fast Tailscale upload & vision encoding

FOOD_PROMPT = """Read the microwave cooking instructions on this food package for a user with a developmental disability.
Keep your thinking under 3 sentences.
Extract:
1. "food_name": short name of the food item.
2. "target_sec": total microwave cooking time in seconds (integer).
3. "cooldown_sec": standing/cooling time in seconds required AFTER microwaving (integer, e.g. 60 for 1 minute, 120 for 2 minutes, or 0 if none stated).
4. "prep_steps": short single-action steps done BEFORE putting the food into the microwave (removing metal foil/lids because metal causes sparks, venting film, adding exact water). Do NOT include putting it in the microwave or pressing start.
5. "post_cook_steps": short single-action steps done AFTER cooling (using an oven mitt or towel, stirring, removing film carefully away from face).

Reply ONLY with valid JSON:
- If readable: {"found": true, "food_name": "<food name>", "target_sec": <int>, "cooldown_sec": <int>, "prep_steps": ["<step 1>"], "post_cook_steps": ["<step 1>"]}
- If not readable yet: {"found": false}"""

# --- Hardware & Vision Configuration ---
MOTOR_GPIO_PINS = (17, 18, 27, 22)   # IN1, IN2, IN3, IN4
MOTOR_STEP_DELAY = 0.0026             # Fast, smooth 90° turn (~2.0 seconds per side)
MOTOR_CLOCKWISE = True               # Flip to False to reverse turntable direction
#STEPS_PER_SIDE = 1138                # 1024 = exact 90° (4 sides); 1138 = 100° (4 sides + 40° offset on lap 2)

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
        while self._alive:
            if not self.is_running or not self.devices:
                time.sleep(0.02)
                continue

            pattern = HALF_STEP_SEQ[self._step_idx]
            for dev, val in zip(self.devices, pattern):
                if val:
                    dev.on()
                else:
                    dev.off()

            step_dir = 1 if self.clockwise else -1
            self._step_idx = (self._step_idx + step_dir) % seq_len
            time.sleep(self.step_delay)

    def start(self):
        if not self.is_running:
            self.is_running = True
            print(f"[MOTOR] GPIO {self.pins} -> STEPPING (Turntable ON)")

    def stop(self):
        if self.is_running:
            self.is_running = False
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
            "--autofocus-speed", "fast",
            "--width", str(self.width),
            "--height", str(self.height),
            "--framerate", "15",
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
            status_text = "STATUS: SCANNING (MOTOR HIGH)"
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
        cv2.imshow("MakiMate Phase 1: Turntable Food ID", preview)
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
                print("[CAM] Placement settled! Starting motor and LLM capture.")
                self.scan_ready = True
                self.motor.start()
                return True
        else:
            self.settle_start = None

        return False

    def capture_base64_frame(self) -> str:
        frame = self.latest_frame if self.latest_frame is not None else self._grab_frames()[0]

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
        "prompt": FOOD_PROMPT,
        "images": [b64_image],
        "stream": False,
        "keep_alive": "10m",
        "think": False,
        "options": {
            "temperature": 0.0,
            "num_predict": 2048,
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

            if ready and not llm_in_flight and (time.monotonic() - last_query) >= LLM_QUERY_INTERVAL_SEC:
                b64 = scanner.capture_base64_frame()
                llm_box = {"result": None, "error": None, "done": False}
                llm_in_flight = True
                print(f"[FOOD LLM] Sending frame ({len(b64)} chars) to {model_name}...")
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
