# COMMUNICATION BETWEEN LLM THROUGH TAILSCALE AND RASP. PI
# TOGGLEABLE ACCESSIBLE VOICE & STEP-BY-STEP DIRECTIONS (VOICE_AND_DIRECTIONS = True / False)
# PHASE 1: TURNTABLE FOOD ID -> (OPTIONAL) STEP-BY-STEP PREP WALKTHROUGH WITH MIC CONFIRMATION
# PHASE 2: MICROWAVE TIMER & RELAY SAFETY MONITOR -> (OPTIONAL) COOLDOWN & POST-COOK STEPS

import base64
import io
import json
import os
import queue
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
import os
os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
import cv2
import numpy as np
import requests
from PIL import Image, ImageEnhance, ImageOps
import array
import io
import math

# Pull Phase 1 turntable scanner from the same folder
from turntable_capture import scan_food_on_turntable

from Call_and_Respond_LLM import (
    BT_MAC,
    BT_CHANNEL,
    TIMEOUT,
    BTSerial,
    OUTPUT_DIR,
    BASE64_PATH,
    request_and_save_frame,
)

# ==============================================================================
# MASTER MODE TOGGLE
# True  = Full spoken TTS directions, Vosk mic confirmation, door placement check, and cooldown walkthrough
# False = Silent autonomous scan -> microwave timer & relay monitoring only (no audio I/O or step walkthrough)
# ==============================================================================
VOICE_AND_DIRECTIONS = True

# --- Ollama / Tailscale Configuration ---
OLLAMA_URL = "http://100.124.123.50:11434/api/generate"
MODEL_NAME = "qwen3-vl:8b-instruct"
PROMPT = (
    "Look closely at the 7-segment digital microwave display in the image and transcribe the exact remaining countdown timer. "
    "Note: the upper dot of the colon (:) on this display is burned out, so the separator between minutes and seconds looks like a single bottom dot or period (e.g. '1.30' means '01:30'). "
    "Also, this microwave sometimes displays total seconds directly (such as '90', '.90', '86', or '.86' instead of '1:30' or '1:26'). "
    "ALWAYS convert the time into standard minutes and seconds in MM:SS format (for example, '90' or '.90' MUST be written as '01:30', and '86' or '.86' MUST be written as '01:26' — NEVER output raw seconds like '86' or '00:86'). "
    "Ignore background reflections, clock presets, and labels. "
    "Reply ONLY with the normalized timer in MM:SS format (or NONE if the display is blank or unreadable)."
)
OLLAMA_TIMEOUT = 60.0

# --- Standard Neural Audio TTS Configuration ---
PRIMARY_MODEL_PATH = Path.home() / ".local/share/piper/en_GB-jenny_dioco-medium.onnx"
SECONDARY_MODEL_PATH = Path.home() / ".local/share/piper/en_US-amy-medium.onnx"
PIPER_SAMPLE_RATE = "22050"
PIPER_LENGTH_SCALE = "0.96"    # Calm, clear speaking cadence for accessibility
TTS_SPEECH_RATE_WPM = 145      # Fallback rate if espeak-ng is used

_tts_started = False
_tts_lock = threading.Lock()
_speak_serial_lock = threading.Lock()
_speech_q: queue.Queue[bytes] = queue.Queue()
_piper_proc: subprocess.Popen | None = None
_aplay_proc: subprocess.Popen | None = None
_last_piper_chunk_ts: float = 0.0
_piper_chunk_count: int = 0
_playback_end_ts: float = 0.0




def _ensure_tts_stream() -> bool:
    """Starts persistent Piper TTS + low-buffer aplay stream once so responses are near-instant."""
    global _tts_started, _piper_proc, _aplay_proc, _last_piper_chunk_ts, _piper_chunk_count, _playback_end_ts
    with _tts_lock:
        if (
            _tts_started
            and _piper_proc is not None
            and _piper_proc.poll() is None
            and _aplay_proc is not None
            and _aplay_proc.poll() is None
        ):
            return True

        if not shutil.which("aplay"):
            return False

        local_piper = Path.home() / ".local/bin/piper"
        piper_bin = shutil.which("piper") or (str(local_piper) if local_piper.exists() else None)
        model_path = PRIMARY_MODEL_PATH if PRIMARY_MODEL_PATH.exists() else SECONDARY_MODEL_PATH
        if not piper_bin or not model_path.exists():
            return False

        import math
        import struct

        # Unmute and set volume on active default sink (or PIPEWIRE_NODE if set, e.g. hdmi_monitor)
        target_sink = os.environ.get("PIPEWIRE_NODE", "@DEFAULT_AUDIO_SINK@")
        if shutil.which("wpctl"):
            subprocess.run(["wpctl", "set-mute", target_sink, "0"], check=False, stderr=subprocess.DEVNULL)
            subprocess.run(["wpctl", "set-volume", target_sink, "0.85"], check=False, stderr=subprocess.DEVNULL)

        sr = int(PIPER_SAMPLE_RATE)
        # Single startup wake-up pulse (0.25s 45Hz + 0.05s silence)
        wake_samples = [int(400 * math.sin(2 * math.pi * 45 * i / sr)) for i in range(int(sr * 0.25))]
        startup_pulse = struct.pack(f"<{len(wake_samples)}h", *wake_samples) + (b"\x00\x00" * int(sr * 0.05))

        # Exact 40ms silence (882 samples @ 22050Hz) matches 0.04s timeout with zero buffer creep
        keepalive_chunk = b"\x00\x00" * 882

        _piper_proc = subprocess.Popen(
            [
                piper_bin,
                "--model", str(model_path),
                "--length_scale", PIPER_LENGTH_SCALE,
                "--output-raw",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )

        _aplay_proc = subprocess.Popen(
            [
                "aplay",
                "-r", PIPER_SAMPLE_RATE,
                "-f", "S16_LE",
                "-c", "1",
                "-t", "raw",
                "--buffer-time=60000",
                "-",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def _piper_reader(proc: subprocess.Popen) -> None:
            global _last_piper_chunk_ts, _piper_chunk_count
            while proc.poll() is None:
                try:
                    chunk = os.read(proc.stdout.fileno(), 4096)
                except OSError:
                    break
                if not chunk:
                    break
                _last_piper_chunk_ts = time.monotonic()
                _piper_chunk_count += 1
                _speech_q.put(chunk)

        def _audio_feeder(proc: subprocess.Popen) -> None:
            global _playback_end_ts
            try:
                proc.stdin.write(startup_pulse)
                proc.stdin.flush()
            except BrokenPipeError:
                return

            bytes_per_sec = sr * 2.0
            while proc.poll() is None:
                try:
                    pcm = _speech_q.get(timeout=0.04)
                    proc.stdin.write(pcm)
                    proc.stdin.flush()
                    now = time.monotonic()
                    _playback_end_ts = max(now, _playback_end_ts) + (len(pcm) / bytes_per_sec)
                except queue.Empty:
                    try:
                        proc.stdin.write(keepalive_chunk)
                        proc.stdin.flush()
                    except BrokenPipeError:
                        break
                except BrokenPipeError:
                    break

        threading.Thread(target=_piper_reader, args=(_piper_proc,), daemon=True).start()
        threading.Thread(target=_audio_feeder, args=(_aplay_proc,), daemon=True).start()
        _tts_started = True
        return True


def _shutdown_tts_stream() -> None:
    """Cleanly terminates persistent Piper and aplay processes on exit."""
    for proc in (_piper_proc, _aplay_proc):
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                pass


# --- Offline Microphone Speech Recognition (Vosk) Configuration ---
VOSK_MODEL_DIR = Path.home() / ".local/share/vosk/vosk-model-small-en-us-0.15"
MIC_SAMPLE_RATE = 16000
STEP_REMINDER_SEC = 45.0       # Gently remind the user if they haven't confirmed a step after 45s

CONFIRM_WORDS = {
    "done", "next", "ready", "yes", "yeah", "yep", "finished", "complete", "completed", "ok", "okay", "continue"
}
REPEAT_WORDS = {
    "repeat", "again", "pardon", "sorry", "huh"
}
HELP_WORDS = {
    "help", "stop", "wait", "pause", "caregiver"
}

# --- Preview & Display Configuration ---
SHOW_PHASE2_PREVIEW = True
PHASE2_WINDOW_NAME = "MakiMate Phase 2: MicroMate Microwave Display"
PHASE2_WINDOW_PLACED = False
LAST_PHASE2_BLANK_IMAGE: str | None = None

# --- Target Cook Time, Cooldown & Cumulative Safety Thresholds ---
DEFAULT_TARGET_SECONDS = 47    # Fallback only if turntable scan is skipped
ACTIVE_TARGET_SECONDS = DEFAULT_TARGET_SECONDS
ACTIVE_COOLDOWN_SECONDS = 0
ACTIVE_FOOD_NAME = "your food"
ACTIVE_PREP_STEPS: list[str] = []
ACTIVE_POST_COOK_STEPS: list[str] = []

EXCESSIVE_WARN_PCT = 0.25      # +25% over target -> warn to open door immediately
RELAY_CUTOFF_PCT = 0.50        # +50% over target -> trigger relay: 1

# --- Wall-Clock Timeout & Display Safeguards ---
EMPTY_IDLE_TIMEOUT_SEC = 45.0  # Wait up to 45 real seconds for user to enter time after door close
MAX_BLANK_READS = 6            # Consecutive NONE/black reads after cooking -> power cut
MAX_STALLED_READS = 8          # Consecutive unchanged timer reads -> user pressed Stop/Pause
DOOR_CLOSE_SETTLE_SEC = 1.5    # Confirm door stayed closed for 1.5s before starting cook cycle
DOOR_OPEN_CONFIRM_SEC = 3.5    # Require 3.5s of uninterrupted '0' (no '1' blips) to abort mid-cycle
DOOR_PLACEMENT_OPEN_MIN_SEC = 1.0 # Door must stay open for >= 1.0s during placement to count as food put in
DOOR_OPEN_DEBOUNCE_SEC = 0.25      # Ignore brief '0' blips shorter than 0.25s
DOOR_PLACEMENT_OPEN_MIN_SEC = 1.0  # Door must stay open for >= 1.0s during placement to count as food put in
DOOR_CLOSE_VERIFY_SEC = 0.30       # Require '1' to hold for 0.30s after >= 1.0s open before confirming close

def speak_text(text: str, blocking: bool = False) -> None:
    """
    Speaks text out loud in real time using persistent Piper neural TTS.
    Does nothing when VOICE_AND_DIRECTIONS is False.
    """
    if not VOICE_AND_DIRECTIONS:
        return

    clean_text = " ".join(text.strip().split())
    if not clean_text:
        return

    print(f"[AUDIO TTS] Speaking: \"{clean_text}\"")

    def _dispatch() -> None:
        with _speak_serial_lock:
            try:
                if _ensure_tts_stream() and _piper_proc is not None and _piper_proc.stdin is not None:
                    # Wake sleeping speaker amp after >=0.20s gap and always pad 180ms before sharp initial consonants like "Step"
                    import struct
                    sr = int(PIPER_SAMPLE_RATE)
                    if time.monotonic() > (_playback_end_ts + 0.20):
                        wake_samples = [int(450 * math.sin(2 * math.pi * 45 * i / sr)) for i in range(int(sr * 0.35))]
                        wake_pulse = struct.pack(f"<{len(wake_samples)}h", *wake_samples) + (b"\x00\x00" * int(sr * 0.18))
                        _speech_q.put(wake_pulse)
                    else:
                        _speech_q.put(b"\x00\x00" * int(sr * 0.18))

                    start_count = _piper_chunk_count
                    dispatch_ts = time.monotonic()
                    _piper_proc.stdin.write((clean_text + "\n").encode("utf-8"))
                    _piper_proc.stdin.flush()

                    if blocking:
                        # 1. Wait for Piper to emit the first PCM chunk for this utterance
                        while _piper_chunk_count == start_count and (time.monotonic() - dispatch_ts) < 5.0:
                            time.sleep(0.01)

                        # 2. Wait until Piper finishes streaming all chunks for this sentence
                        while (time.monotonic() - _last_piper_chunk_ts) < 0.07:
                            time.sleep(0.01)

                        # 3. Wait until queued audio finishes playing out of the speaker
                        while not _speech_q.empty() or time.monotonic() < _playback_end_ts:
                            time.sleep(0.01)
                        time.sleep(0.15)  # Brief settle before opening mic
                    return

                if shutil.which("espeak-ng"):
                    subprocess.run(
                        ["espeak-ng", "-s", str(TTS_SPEECH_RATE_WPM), "-v", "en-us", clean_text],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                elif shutil.which("espeak"):
                    subprocess.run(
                        ["espeak", "-s", str(TTS_SPEECH_RATE_WPM), clean_text],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    print("[AUDIO WARN] No TTS engine found. Install piper-tts or espeak-ng.")
            except Exception as e:
                print(f"[AUDIO WARN] Could not play TTS audio ({e}).")

    if blocking:
        _dispatch()
    else:
        threading.Thread(target=_dispatch, daemon=True).start()

def parse_door_line(raw_line: bytes) -> str | None:
    """Parses 'DOOR_STATE:1' or 'DOOR_STATE:0' from serial bytes; returns '1', '0', or None."""
    line = raw_line.decode("utf-8", errors="ignore").strip()
    if line.startswith("DOOR_STATE:"):
        val = line.split(":", 1)[1].strip()
        if val in ("0", "1"):
            return val
    return None


class VoiceConfirmationListener:
    """
    Offline microphone listener using Vosk + sounddevice.
    Listens for 'done'/'next'/'ready' to confirm a step, 'repeat' to hear it again,
    or 'help' to pause. Also verifies microwave door open (0) -> close (1) during placement.
    Automatically locks onto the RØDE NT-USB+ microphone via wpctl even if replugged.
    Disabled automatically when VOICE_AND_DIRECTIONS is False.
    """

    def __init__(self, model_dir: Path = VOSK_MODEL_DIR):
        self.available = False
        self.model = None
        if not VOICE_AND_DIRECTIONS:
            return

        try:
            import sounddevice as sd
            from vosk import Model, SetLogLevel

            SetLogLevel(-1)
            if not model_dir.exists():
                print(f"[MIC WARN] Vosk model not found at {model_dir}. Falling back to keyboard Enter confirmation.")
                return

            self.sd = sd
            self.model = Model(str(model_dir))
            self._select_rode_mic()
            self.available = True
            print(f"[MIC] Offline speech recognition ready ({model_dir.name}).")
        except Exception as e:
            print(f"[MIC WARN] Microphone speech recognition unavailable ({e}). Falling back to keyboard Enter.")

    def _select_rode_mic(self) -> None:
        """Finds the RØDE NT-USB+ source ID in wpctl and sets it as the default input."""
        if not shutil.which("wpctl"):
            return
        try:
            out = subprocess.check_output(["wpctl", "status"], text=True, stderr=subprocess.DEVNULL)
            in_audio = False
            in_sources = False
            for line in out.splitlines():
                stripped = line.strip()
                if stripped == "Audio":
                    in_audio = True
                elif stripped in ("Video", "Settings"):
                    in_audio = False
                    in_sources = False
                elif in_audio and "Sources:" in stripped:
                    in_sources = True
                elif in_audio and in_sources and ("Sink" in stripped or "Streams:" in stripped):
                    in_sources = False
                elif in_audio and in_sources:
                    lower = stripped.lower()
                    if "røde" in lower or "rode" in lower:
                        match = re.search(r"(\d+)\.", stripped)
                        if match:
                            source_id = match.group(1)
                            subprocess.run(["wpctl", "set-default", source_id], check=False)
                            subprocess.run(["wpctl", "set-volume", source_id, "0.78"], check=False)
                            return
        except Exception as e:
            print(f"[MIC WARN] Could not auto-select RØDE mic via wpctl ({e}).")

    def _check_keyboard_enter(self) -> str | None:
        """Non-blocking check for Enter ('done') or 'r' ('repeat') in terminal."""
        if select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline().strip().lower()
            if line in ("r", "repeat"):
                return "repeat"
            return "confirm"
        return None

    def _poll_door_transition(self, ser, door_tracker: dict) -> bool:
        if ser is None:
            return False
        now = time.monotonic()
        open_settle = globals().get("DOOR_OPEN_DEBOUNCE_SEC", 0.25)
        close_settle = globals().get("DOOR_CLOSE_VERIFY_SEC", 0.30)
        bounce_win = globals().get("DOOR_BOUNCE_WINDOW_SEC", 0.06)

        door_tracker.setdefault("confirmed_state", None)
        door_tracker.setdefault("last_val", None)
        door_tracker.setdefault("last_val_since", None)
        door_tracker.setdefault("prev_val", None)
        door_tracker.setdefault("prev_val_dur", 0.0)
        door_tracker.setdefault("opened_since", None)
        door_tracker.setdefault("opened_for_placement", False)
        door_tracker.setdefault("closed_after_placement", False)

        try:
            waiting = ser.in_waiting
        except Exception:
            door_tracker["confirmed_state"] = None
            door_tracker["last_val"] = None
            door_tracker["last_val_since"] = None
            door_tracker["prev_val"] = None
            door_tracker["prev_val_dur"] = 0.0
            door_tracker["opened_since"] = None
            door_tracker["opened_for_placement"] = False
            door_tracker["closed_after_placement"] = False
            door_tracker["needs_reconnect"] = True
            return False

        while waiting > 0:
            try:
                raw_line = ser.readline()
                waiting = ser.in_waiting
            except Exception:
                door_tracker["confirmed_state"] = None
                door_tracker["last_val"] = None
                door_tracker["last_val_since"] = None
                door_tracker["prev_val"] = None
                door_tracker["prev_val_dur"] = 0.0
                door_tracker["opened_since"] = None
                door_tracker["opened_for_placement"] = False
                door_tracker["closed_after_placement"] = False
                door_tracker["needs_reconnect"] = True
                return False
            val = parse_door_line(raw_line)
            if val in ("0", "1"):
                last_v = door_tracker.get("last_val")
                last_s = door_tracker.get("last_val_since")
                if val != last_v:
                    if last_v is not None and last_s is not None:
                        door_tracker["prev_val"] = last_v
                        door_tracker["prev_val_dur"] = now - last_s
                    door_tracker["last_val"] = val
                    door_tracker["last_val_since"] = now

        last_v = door_tracker.get("last_val")
        last_s = door_tracker.get("last_val_since")
        if last_v is not None and last_s is not None:
            held_for = now - last_s
            eff_since = last_s
            if (
                door_tracker.get("prev_val") == last_v
                and door_tracker.get("prev_val_dur", 0.0) > 0.0
                and held_for < bounce_win
            ):
                eff_since = last_s - door_tracker["prev_val_dur"]

            needed = open_settle if last_v == "0" else close_settle
            if (now - eff_since) >= needed and door_tracker.get("confirmed_state") != last_v:
                door_tracker["confirmed_state"] = last_v
                if last_v == "0":
                    door_tracker["opened_since"] = eff_since
                    door_tracker["opened_for_placement"] = True
                    door_tracker["closed_after_placement"] = False
                    print("  [DOOR CHECK] Microwave door OPENED (0) detected!")
                elif last_v == "1":
                    if door_tracker.get("opened_for_placement"):
                        opened_at = door_tracker.get("opened_since")
                        dur = (now - opened_at) if opened_at is not None else DOOR_PLACEMENT_OPEN_MIN_SEC
                        door_tracker["closed_after_placement"] = True
                        print(f"  [DOOR CHECK] Microwave door CLOSED (1) after being open {dur:.2f}s — food placement verified!")
                        return True
                    else:
                        door_tracker["opened_since"] = None

        opened_since = door_tracker.get("opened_since")
        if (
            door_tracker.get("confirmed_state") == "0"
            and opened_since is not None
            and (now - opened_since) >= DOOR_PLACEMENT_OPEN_MIN_SEC
            and not door_tracker.get("opened_for_placement")
        ):
            door_tracker["opened_for_placement"] = True
            print("  [DOOR CHECK] Door held open >= 1.0s — ready for you to close the door once food is inside.")

        return bool(door_tracker.get("closed_after_placement"))

    def wait_for_step_confirmation(
        self,
        step_num: int,
        total_steps: int,
        step_text: str,
        ser: BTSerial | None = None,
        door_tracker: dict | None = None,
        require_door_cycle: bool = False,
    ) -> str:
        """
        Blocks until the user confirms the current step via voice ('done', 'next', 'ready', 'yes')
        or keyboard Enter.
        When `require_door_cycle=True`, the user MUST open ('0') and close ('1') the microwave door
        before advancing (unless overridden manually with Enter in terminal).
        """
        if door_tracker is None:
            door_tracker = {"state": None, "opened_for_placement": False, "closed_after_placement": False}

        if not self.available:
            if require_door_cycle and ser is not None:
                print("  >>> Waiting for microwave door to OPEN (0) and then CLOSE (1) [or press ENTER to override]...")
                while True:
                    if self._check_keyboard_enter() == "confirm":
                        return "door_verified"
                    if self._poll_door_transition(ser, door_tracker):
                        return "door_verified"
                    time.sleep(0.05)
            input(f"  >>> Press [ENTER] when Step {step_num} of {total_steps} is complete: ")
            return "confirm"

        from vosk import KaldiRecognizer

        audio_q: queue.Queue[bytes] = queue.Queue()

        def _audio_callback(indata, frames, time_info, status):
            audio_q.put(bytes(indata))

        allowed_vocab = sorted(CONFIRM_WORDS | REPEAT_WORDS | HELP_WORDS) + ["[unk]"]
        rec = KaldiRecognizer(self.model, MIC_SAMPLE_RATE, json.dumps(allowed_vocab))
        rec.SetWords(False)
        last_partial_hits: set[str] = set()
        partial_streak = 0

        MIN_SPEECH_RMS = 780.0
        SNR_MULTIPLIER = 2.6
        noise_floor = 300.0
        speech_hold_until = 0.0
        last_reminder_ts = time.monotonic()

        if require_door_cycle:
            print("  [DOOR + MIC CHECK] Waiting for microwave door to OPEN (0) and CLOSE (1)...")
        else:
            print(f"  [MIC LISTENING] Say 'Done' or 'Next' when finished with Step {step_num}, or 'Repeat'...")

        try:
            with self.sd.RawInputStream(
                samplerate=MIC_SAMPLE_RATE,
                blocksize=800,
                dtype="int16",
                channels=1,
                callback=_audio_callback,
            ):
                time.sleep(0.90)
                while not audio_q.empty():
                    audio_q.get_nowait()
                rec.Reset()
                while True:
                    if ser is not None:
                        door_cycled = self._poll_door_transition(ser, door_tracker)
                        if require_door_cycle and door_cycled:
                            return "door_verified"

                    kb_action = self._check_keyboard_enter()
                    if kb_action is not None:
                        print(f"  [KEYBOARD BYPASS] '{kb_action}' triggered via terminal.")
                        if require_door_cycle and kb_action == "confirm":
                            return "door_verified"
                        return kb_action

                    if (time.monotonic() - last_reminder_ts) >= STEP_REMINDER_SEC:
                        last_reminder_ts = time.monotonic()
                        if require_door_cycle:
                            if not door_tracker.get("opened_for_placement"):
                                speak_text(
                                    "I haven't detected the microwave door opening yet. "
                                    "Please open the microwave door, place your food inside, and close the door.",
                                    blocking=True,
                                )
                            else:
                                speak_text(
                                    "The microwave door is still open. Please close the door firmly to continue.",
                                    blocking=True,
                                )
                        else:
                            speak_text(
                                f"Take your time. When you finish step {step_num}, let me know when you finish, or ask me to repeat.",
                                blocking=True,
                            )
                        time.sleep(0.35)
                        while not audio_q.empty():
                            audio_q.get_nowait()
                        rec.Reset()

                    try:
                        data = audio_q.get(timeout=0.05)
                    except queue.Empty:
                        continue

                    samples = array.array("h", data)
                    rms = math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0
                    now = time.monotonic()

                    threshold = max(MIN_SPEECH_RMS, noise_floor * SNR_MULTIPLIER)
                    if rms >= threshold:
                        speech_hold_until = now + 0.45
                    elif now > speech_hold_until:
                        noise_floor = (0.92 * noise_floor) + (0.08 * rms)
                        continue

                    if rec.AcceptWaveform(data):
                        res = json.loads(rec.Result())
                        heard = res.get("text", "").strip().lower()
                        last_partial_hits = set()
                        partial_streak = 0
                    else:
                        partial = json.loads(rec.PartialResult()).get("partial", "").strip().lower()
                        partial_hits = set(re.findall(r"[a-z]+", partial)) & (CONFIRM_WORDS | REPEAT_WORDS | HELP_WORDS)
                        if partial_hits and partial_hits == last_partial_hits:
                            partial_streak += 1
                        else:
                            last_partial_hits = partial_hits
                            partial_streak = 1 if partial_hits else 0

                        if partial_streak >= 3:
                            heard = partial
                            last_partial_hits = set()
                            partial_streak = 0
                            rec.Reset()
                        else:
                            continue

                    if not heard or heard == "[unk]":
                        continue

                    words = set(re.findall(r"[a-z]+", heard))
                    if words & HELP_WORDS:
                        print(f"  [MIC HEARD] '{heard}' -> Help requested")
                        return "help"
                    if words & REPEAT_WORDS:
                        print(f"  [MIC HEARD] '{heard}' -> Repeat requested")
                        return "repeat"
                    if words & CONFIRM_WORDS:
                        if require_door_cycle and not door_tracker.get("closed_after_placement"):
                            print(f"  [MIC HEARD] '{heard}' -> Waiting for door open/close check before advancing!")
                            if not door_tracker.get("opened_for_placement"):
                                speak_text(
                                    "Before we start the timer, please open the microwave door, put your food inside, and close the door.",
                                    blocking=True,
                                )
                            else:
                                speak_text(
                                    "Please close the microwave door firmly so I know your food is inside.",
                                    blocking=True,
                                )
                            while not audio_q.empty():
                                audio_q.get_nowait()
                            rec.Reset()
                            continue
                        print(f"  [MIC HEARD] '{heard}' -> Step confirmed!")
                        return "confirm"
        except Exception as e:
            print(f"[MIC WARN] Audio stream error ({e}). Falling back to Enter key.")
            input(f"  >>> Press [ENTER] when Step {step_num} of {total_steps} is complete: ")
            return "door_verified" if require_door_cycle else "confirm"

def format_keypad_digits(total_seconds: int) -> str:
    """Formats seconds into clear keypad button presses (e.g. 210s -> '3, 3, 0')."""
    mins, secs = divmod(max(0, int(total_seconds)), 60)
    if mins > 0:
        digits = f"{mins}{secs:02d}"
    else:
        digits = str(secs)
    return ", ".join(digits)


def _poll_latest_door_state(ser: BTSerial | None, door_tracker: dict | None) -> str | None:
    """Drains pending door sensor lines from serial and updates door_tracker['state']."""
    if ser is None:
        return door_tracker.get("state") if door_tracker is not None else None
    try:
        while ser.in_waiting > 0:
            raw_val = parse_door_line(ser.readline())
            if raw_val in ("0", "1"):
                val = settle_door_state(ser, raw_val, settle_sec=DOOR_CLOSE_SETTLE_SEC)
                if door_tracker is not None:
                    door_tracker["state"] = val
                    if val == "0":
                        door_tracker["opened_for_placement"] = True
                    elif val == "1" and door_tracker.get("opened_for_placement"):
                        door_tracker["closed_after_placement"] = True
    except OSError:
        pass
    return door_tracker.get("state") if door_tracker is not None else None


def _wait_for_door_closed(
    ser: BTSerial | None,
    door_tracker: dict | None,
    listener: VoiceConfirmationListener,
) -> bool:
    """
    Checks the microwave door state after the food placement step:
      - If state is '1' OR None (never opened / untouched since startup), skips the close prompt.
      - Only if the door is actively open ('0'), prompts the user to close it and polls
        non-blockingly until '1' arrives (with a 1-reminder / Enter override safeguard).
    """
    if door_tracker is not None:
        listener._poll_door_transition(ser, door_tracker)
    current_state = _poll_latest_door_state(ser, door_tracker)
    if door_tracker is not None and door_tracker.get("last_val") in ("0", "1"):
        current_state = door_tracker["last_val"]

    if current_state != "0":
        print(f"[DOOR CHECK] Microwave door is closed/ready (state={current_state}) — skipping close prompt.")
        return True

    if ser is None:
        return False

    print("[DOOR CHECK] Door is open (0). Asking user to close microwave door...")
    speak_text(
        "Good job. Now close the microwave door firmly. I am watching for the door to close.",
        blocking=True,
    )
    last_reminder = time.monotonic()
    while True:
        if door_tracker is not None:
            listener._poll_door_transition(ser, door_tracker)
        state = _poll_latest_door_state(ser, door_tracker)
        if door_tracker is not None and door_tracker.get("last_val") == "1":
            state = "1"

        if state == "1":
            if door_tracker is not None:
                door_tracker["state"] = "1"
            print("[DOOR CHECK] Microwave door closed (1) verified!")
            return True

        if listener._check_keyboard_enter() == "confirm":
            if door_tracker is not None:
                door_tracker["state"] = "1"
                door_tracker["last_val"] = "1"
            return True

        if (time.monotonic() - last_reminder) >= STEP_REMINDER_SEC:
            last_reminder = time.monotonic()
            speak_text(
                "The microwave door is still open. Please push the door closed until it clicks.",
                blocking=True,
            )
        time.sleep(0.05)


def run_prep_and_microwave_placement(
    food_name: str,
    target_sec: int,
    prep_steps: list[str],
    listener: VoiceConfirmationListener,
    ser: BTSerial | None = None,
    door_tracker: dict | None = None,
) -> bool:
    """
    Granular pre-cook walkthrough:
      1) Prep steps (if any) with voice confirmation
      2) Place food inside the microwave with voice confirmation
      3) Verify door is closed (skips prompt if already closed)
      4) Turn microwave relay ON and instruct keypad entry (Clear/Stop -> digits -> Start)
    """
    if not VOICE_AND_DIRECTIONS:
        return False

    spoken_time = format_spoken_duration(target_sec)
    keypad_buttons = format_keypad_digits(target_sec)

    base_prep = [
        s for s in prep_steps
        if not any(phrase in s.lower() for phrase in ("in the microwave", "into the microwave", "in microwave"))
    ]
    if not base_prep:
        base_prep = [
            "Remove any plastic wrap, foil, or metal lids from the container so there are no sparks."
        ]

    place_step = f"Open the microwave door and place {food_name} in the center of the tray."
    keypad_step = (
        f"Press Clear or Stop first, press {keypad_buttons} for {spoken_time}, and then press Start."
    )

    all_spoken_steps = base_prep + [place_step, keypad_step]
    total_steps = len(all_spoken_steps)

    intro = (
        f"I found the directions for {food_name}. "
        f"Let's take this one small step at a time."
    )
    print(f"\n=== PHASE 1B: GUIDED PREP WALKTHROUGH ({total_steps} Steps) ===")
    speak_text(intro, blocking=True)
    time.sleep(0.25)

    # 1. Run prep steps + food placement step (each confirmed by voice)
    interactive_steps = base_prep + [place_step]
    idx = 0
    place_door_strikes = 0
    while idx < len(interactive_steps):
        step_num = idx + 1
        step_text = interactive_steps[idx]
        is_place_step = (idx == len(interactive_steps) - 1)

        if is_place_step and door_tracker is not None and place_door_strikes == 0:
            door_tracker["seen_closed_baseline"] = (_poll_latest_door_state(ser, door_tracker) == "1")
            door_tracker["opened_for_placement"] = False
            door_tracker["closed_after_placement"] = False

        print(f"\n[PREP STEP {step_num}/{total_steps}] {step_text}")
        if is_place_step:
            spoken_step = (
                f"Step {step_num} of {total_steps}. {step_text} "
                "Tell me when you have placed it inside."
            )
        else:
            spoken_step = f"Step {step_num} of {total_steps}. {step_text} Say done when you finish."
        speak_text(spoken_step, blocking=True)

        action = listener.wait_for_step_confirmation(
            step_num=step_num,
            total_steps=total_steps,
            step_text=step_text,
            ser=ser,
            door_tracker=door_tracker,
            require_door_cycle=False,
        )
        if door_tracker is not None:
            listener._poll_door_transition(ser, door_tracker)
        cur_door = _poll_latest_door_state(ser, door_tracker)

        if action == "repeat":
            speak_text("No problem. Let me repeat that step.", blocking=True)
            time.sleep(0.2)
            continue

        if action == "help":
            speak_text(
                "Okay, I am pausing right here. Take your time or ask a helper. "
                "Say repeat when you want to hear the step again, or say done to move on.",
                blocking=True,
            )
            continue

        # On food placement step, gently remind once if door never opened (2-strike fail-operational override)
        if is_place_step and ser is not None:
            saw_open = bool(
                (door_tracker is not None and (door_tracker.get("opened_for_placement") or door_tracker.get("last_val") == "0"))
                or cur_door == "0"
            )
            if not saw_open:
                place_door_strikes += 1
                if place_door_strikes < 2:
                    print("[PLACEMENT CHECK] User said done, but door has not opened yet — reminding once.")
                    speak_text(
                        f"It looks like the microwave door has not been opened yet. "
                        f"Please open the door, place {food_name} inside, and say done.",
                        blocking=True,
                    )
                    continue
                print("[PLACEMENT OVERRIDE] Proceeding after 2 verbal confirmations (fail-operational mode).")

        if not is_place_step:
            speak_text("Good job. Next step.", blocking=True)
            time.sleep(0.2)
        idx += 1

    # 2. Door-close verification (moves straight to keypad step if door is already closed)
    door_closed = _wait_for_door_closed(ser, door_tracker, listener)

    # 3. Turn microwave relay ON right before reading the keypad entry step
    if ser is not None:
        print("[RELAY] Turning microwave relay ON before keypad instruction...")
        send_relay_command(ser, 1)
        time.sleep(0.2)

    final_step_num = total_steps
    print(f"\n[PREP STEP {final_step_num}/{total_steps}] {keypad_step}")
    speak_text(
        f"Last step, step {final_step_num} of {total_steps}. The microwave is ready. "
        f"{keypad_step} I will watch the timer start.",
        blocking=False,
    )
    return door_closed


def wait_with_user_for_cooldown(
    food_name: str,
    cooldown_sec: int,
    listener: VoiceConfirmationListener,
    ser: BTSerial | None = None,
    door_tracker: dict | None = None,
) -> tuple[bool, str | None]:
    """
    Actively waits with the user during the required cooldown period after cooking finishes,
    providing calm 30-second progress updates and watching the door sensor.
    If the user opens the door early, speaks ONE gentle reminder with remaining time and logs
    door_has_opened = True.
    Returns (door_has_opened, latest_door_state).
    """
    if door_tracker is not None:
        door_tracker["state"] = "1"
        door_tracker["last_val"] = "1"
        door_tracker["confirmed_state"] = "1"
        door_tracker["opened_since"] = None
        door_tracker["opened_for_placement"] = False
        door_tracker["closed_after_placement"] = False
    door_has_opened = False
    latest_door_state = "1"

    if not VOICE_AND_DIRECTIONS or cooldown_sec <= 0:
        return door_has_opened, latest_door_state

    spoken_cooldown = format_spoken_duration(cooldown_sec)
    print(f"\n=== ACTIVE COOLDOWN TIMER ({cooldown_sec}s / {format_mmss(cooldown_sec)}) ===")
    speak_text(
        f"Your {food_name} is done cooking, and it is very hot right now. "
        f"Leave it inside the microwave with the door closed for {spoken_cooldown} so it can cool down safely. "
        "I will tell you when it is okay to take it out.",
        blocking=True,
    )

    start_ts = time.monotonic()
    last_printed_sec = -1
    announced_marks: set[int] = set()
    ten_sec_announced = False
    early_open_reminded = False

    while True:
        elapsed = time.monotonic() - start_ts
        remaining = max(0.0, cooldown_sec - elapsed)
        if remaining <= 0:
            break

        rem_sec = int(math.ceil(remaining))

        # Poll door sensor during cooldown
        cur_state = _poll_latest_door_state(ser, door_tracker)
        if cur_state is not None:
            latest_door_state = cur_state
            if cur_state == "0":
                door_has_opened = True
                if not early_open_reminded:
                    early_open_reminded = True
                    spoken_left = format_spoken_duration(rem_sec)
                    print(f"\n[COOLDOWN DOOR OPEN] User opened door early with {format_mmss(rem_sec)} left (logged open=True).")
                    speak_text(
                        f"Your {food_name} is still cooling down so it does not burn your mouth. "
                        f"Please wait {spoken_left} before eating.",
                        blocking=False,
                    )

        if rem_sec != last_printed_sec:
            last_printed_sec = rem_sec
            sys.stdout.write(
                f"\r[COOLDOWN] Food cooling down safely — {format_mmss(rem_sec)} remaining ({rem_sec}s)   "
            )
            sys.stdout.flush()
            if LAST_PHASE2_BLANK_IMAGE:
                render_micromate_preview(
                    base64_image=LAST_PHASE2_BLANK_IMAGE,
                    timer_text=f"COOL {format_mmss(rem_sec)}",
                    total_cooked_sec=ACTIVE_TARGET_SECONDS,
                    target_sec=ACTIVE_TARGET_SECONDS,
                    status_msg=f"Cooling down ({format_mmss(rem_sec)} left)...",
                    relay_state=0,
                )

        # Speak a calm, encouraging check-in at every 30-second milestone (e.g., 90s, 60s, 30s)
        if (
            rem_sec < cooldown_sec
            and rem_sec >= 30
            and (rem_sec % 30 == 0)
            and rem_sec not in announced_marks
        ):
            announced_marks.add(rem_sec)
            spoken_rem = format_spoken_duration(rem_sec)
            print(f"\n[COOLDOWN CHECK-IN] {format_mmss(rem_sec)} left until food is cool enough to eat.")
            if rem_sec == 30:
                speak_text(
                    "Almost there! Just 30 more seconds until your food is cool enough to eat safely.",
                    blocking=False,
                )
            else:
                speak_text(
                    f"Your {food_name} is still cooling down so it does not burn your mouth. "
                    f"Another {spoken_rem} until it is cool enough to eat.",
                    blocking=False,
                )

        if cooldown_sec >= 20 and not ten_sec_announced and rem_sec == 10:
            ten_sec_announced = True
            print("\n[COOLDOWN CHECK-IN] 10 seconds left.")
            speak_text("Almost ready — just 10 more seconds.", blocking=False)

        if SHOW_PHASE2_PREVIEW:
            cv2.waitKey(1)
        time.sleep(0.15)

    print("\n[COOLDOWN COMPLETE] Safe to open door and remove food!\n")
    return door_has_opened, latest_door_state


def run_post_cook_walkthrough(
    food_name: str,
    cooldown_sec: int,
    post_cook_steps: list[str],
    listener: VoiceConfirmationListener,
    ser: BTSerial | None = None,
    door_tracker: dict | None = None,
) -> None:
    """
    Runs once after the microwave finishes cooking when VOICE_AND_DIRECTIONS is True:
      1) Waits through cooldown (tracking if door opened early)
      2) Prompts user to open door, take out food safely, and close door; confirms removal
         AND ensures the door has been opened at least once and closed before looping back
      3) Delivers a warm, non-confirmed final safety notice ("Be cautious with your first bite...")
    """
    if not VOICE_AND_DIRECTIONS:
        return

    door_has_opened, latest_door_state = wait_with_user_for_cooldown(
        food_name=food_name,
        cooldown_sec=cooldown_sec,
        listener=listener,
        ser=ser,
        door_tracker=door_tracker,
    )

    extra_steps = []
    for s in post_cook_steps:
        sl = s.lower()
        if any(k in sl for k in ("wait 1", "wait one", "wait 2", "wait two", "let stand", "cool enough", "first bite", "cautious")):
            continue
        extra_steps.append(s)

    print("\n=== PHASE 3: POST-COOK REMOVAL & DOOR CHECK ===")
    if door_has_opened:
        removal_prompt = (
            f"Cooldown is finished! Your {food_name} is cool enough to eat now. "
            "If you have not already, carefully take it out using a towel or oven mitt, and close the microwave door. "
            "Tell me when you have taken your food out."
        )
    else:
        removal_prompt = (
            f"Cooldown is finished! Please open the microwave door, carefully take out your {food_name} "
            "using a towel or oven mitt, and close the microwave door. "
            "Tell me when you have taken your food out."
        )

    speak_text(removal_prompt, blocking=True)

    # Reset placement open flag right before cooldown/post-cook tracking
    door_check_strikes = 0

    # Wait for user to confirm food removal AND verify door has been opened at least once & closed
    while True:
        action = listener.wait_for_step_confirmation(
            step_num=1,
            total_steps=1,
            step_text=f"Take out {food_name} and close the microwave door.",
            ser=ser,
            door_tracker=door_tracker,
            require_door_cycle=False,
        )
        cur_state = _poll_latest_door_state(ser, door_tracker)
        if door_tracker is not None and door_tracker.get("opened_for_placement"):
            door_has_opened = True
        if cur_state is not None:
            latest_door_state = cur_state
            if cur_state == "0":
                door_has_opened = True

        if action == "repeat":
            speak_text(removal_prompt, blocking=True)
            continue

        if action == "help":
            speak_text(
                "Take your time. Use a towel or oven mitt to lift your food out safely, close the microwave door, and say done.",
                blocking=True,
            )
            continue

        if ser is not None:
            if not door_has_opened:
                door_check_strikes += 1
                if door_check_strikes >= 2:
                    print("[POST-COOK OVERRIDE] Proceeding after 2 verbal confirmations (door sensor never saw '0').")
                    break
                print("[POST-COOK CHECK] User said done, but door has not opened yet — reminding user.")
                speak_text(
                    f"It looks like the microwave door has not been opened yet. "
                    f"Please open the door, take out your {food_name} carefully, and close the door. Say done when you have it.",
                    blocking=True,
                )
                continue
            if latest_door_state == "0":
                door_check_strikes += 1
                if door_check_strikes >= 2:
                    print("[POST-COOK OVERRIDE] Proceeding after 2 verbal confirmations (door sensor still '0').")
                    break
                print("[POST-COOK CHECK] User said done, but door is still open (0) — reminding to close door.")
                speak_text(
                    "Great job getting your food! Please close the microwave door and say done before we finish.",
                    blocking=True,
                )
                continue

        break

    for s in extra_steps:
        speak_text(f"{s}.", blocking=True)

    # Final non-confirmed safety notice
    print("[POST-COOK COMPLETE] Delivering final safety notice (no confirmation required).\n")
    speak_text(
        f"Enjoy your {food_name}! Please be cautious with your first bite, because the inside can still be warm.",
        blocking=True,
    )


def format_spoken_duration(total_seconds: int) -> str:
    """Converts seconds into natural spoken words (e.g., 150 -> '2 minutes and 30 seconds')."""
    mins, secs = divmod(max(0, int(total_seconds)), 60)
    parts = []
    if mins > 0:
        parts.append(f"{mins} minute" if mins == 1 else f"{mins} minutes")
    if secs > 0:
        parts.append(f"{secs} second" if secs == 1 else f"{secs} seconds")
    return " and ".join(parts) if parts else "0 seconds"


def format_mmss(total_seconds: int | float) -> str:
    secs = max(0, int(round(total_seconds)))
    return f"{secs // 60:02d}:{secs % 60:02d}"


def parse_mmss(raw_text: str) -> int | None:
    """Extracts M:SS, :SS (e.g. ':90'), or bare seconds (e.g. '19', '0') into total seconds."""
    cleaned = raw_text.strip().upper()
    if cleaned == "NONE" or not cleaned:
        return None

    # Bare digits (e.g. "0", "19", "90")
    if re.fullmatch(r"\d{1,3}", cleaned):
        return int(cleaned)

    # Leading colon with no minutes digit (e.g. ":90" -> 90s, ":19" -> 19s)
    leading_colon = re.fullmatch(r":(\d{1,2})", cleaned)
    if leading_colon:
        return int(leading_colon.group(1))

    # Standard M:SS or MM:SS (e.g. "1:30" -> 90s, "00:19" -> 19s)
    match = re.search(r"\b(\d{1,2}):(\d{2})\b", cleaned)
    if not match:
        return None
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    return minutes * 60 + seconds


def get_target_seconds() -> int:
    """Returns required cook time in seconds populated by turntable_capture.py."""
    return ACTIVE_TARGET_SECONDS


def send_relay_command(ser: BTSerial, relay_state: int) -> None:
    """Sends '1' (active) or '0' (inactive) to Pico 2 W over Bluetooth."""
    cmd = b"1" if relay_state == 1 else b"0"
    ser.write(cmd)
    ser.flush()
    time.sleep(0.05)
    print(f"[HW RELAY] Sent '{cmd.decode()}' -> Relay {'ON (1)' if relay_state == 1 else 'OFF (0)'}")


def settle_door_state(ser: BTSerial, initial_val: str, settle_sec: float = DOOR_CLOSE_SETTLE_SEC) -> str:
    """
    Waits until mechanical switch bounce stops for `settle_sec` (1.5s) and returns
    the final settled door state ('0' or '1').
    """
    latest = initial_val
    deadline = time.perf_counter() + settle_sec
    while time.perf_counter() < deadline:
        if ser.in_waiting > 0:
            parsed = parse_door_line(ser.readline())
            if parsed is not None:
                latest = parsed
                deadline = time.perf_counter() + settle_sec
        else:
            time.sleep(0.01)
    return latest


def confirm_door_open(ser: BTSerial, confirm_sec: float = DOOR_OPEN_CONFIRM_SEC) -> bool:
    """
    Returns True ONLY if no '1' (closed contact) arrives during `confirm_sec` (3.5s).
    """
    deadline = time.perf_counter() + confirm_sec
    while time.perf_counter() < deadline:
        if ser.in_waiting > 0:
            parsed = parse_door_line(ser.readline())
            if parsed == "1":
                return False
        else:
            time.sleep(0.02)
    return True


def evaluate_cooking_status(
    total_cooked_sec: int,
    target_sec: int,
    current_read_sec: int | None,
    step_lapsed: int | None,
    idle_remaining_sec: float | None = None,
) -> tuple[str, int]:
    warn_limit = target_sec * (1.0 + EXCESSIVE_WARN_PCT)
    cutoff_limit = target_sec * (1.0 + RELAY_CUTOFF_PCT)

    if total_cooked_sec >= cutoff_limit:
        return "Excessive cook time. Turning off microwave.", 0
    if total_cooked_sec >= warn_limit:
        return "Excessive cook time. Open door immediately.", 0
    if total_cooked_sec >= target_sec:
        return "Cook complete. Open door.", 0

    if total_cooked_sec == 0:
        if current_read_sec is None or current_read_sec == 0:
            rem_str = f" ({idle_remaining_sec:.0f}s left before idle timeout)" if idle_remaining_sec is not None else ""
            return f"Waiting for time entry{rem_str}", 0
        return "Entering time / Waiting for start", 0

    if current_read_sec is None:
        return "Display blank / Power cut", 0
    if current_read_sec == 0:
        return "Insufficient cook time", 0
    if step_lapsed is None or step_lapsed > 0:
        return "cooking", 0

    return "Insufficient cook time", 0


def render_micromate_preview(
    base64_image: str,
    timer_text: str = "Reading...",
    total_cooked_sec: int = 0,
    target_sec: int = DEFAULT_TARGET_SECONDS,
    status_msg: str = "Capturing frame...",
    relay_state: int = 0,
) -> None:
    """
    Decodes the 180-degree rotated MicroMate Arducam frame and renders an OpenCV
    status window showing what the microwave camera sees in real time.
    """
    if not SHOW_PHASE2_PREVIEW or not base64_image:
        return

    try:
        raw_bytes = base64.b64decode(base64_image)
        arr = np.frombuffer(raw_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return

        frame = cv2.rotate(frame, cv2.ROTATE_180)
        preview = cv2.resize(frame, (800, 600))

        if relay_state == 1:
            banner_color = (0, 0, 255)
        elif "Excessive" in status_msg or "complete" in status_msg:
            banner_color = (0, 215, 255)
        elif status_msg == "cooking":
            banner_color = (0, 255, 0)
        else:
            banner_color = (220, 220, 220)

        cv2.rectangle(preview, (10, 10), (790, 130), (20, 20, 20), -1)
        cv2.putText(
            preview,
            f"MICROMATE DISPLAY: {timer_text}   |   RELAY: {relay_state}",
            (20, 44),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.78,
            banner_color,
            2,
        )
        cv2.putText(
            preview,
            f"Cooked: {format_mmss(total_cooked_sec)} / Target: {format_mmss(target_sec)}",
            (20, 82),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (255, 255, 255),
            2,
        )
        cv2.putText(
            preview,
            f"Status: {status_msg}",
            (20, 115),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.58,
            banner_color,
            1,
        )

        preview = cv2.resize(preview, (600, 450), interpolation=cv2.INTER_AREA)
        global PHASE2_WINDOW_PLACED
        if not PHASE2_WINDOW_PLACED:
            cv2.namedWindow(PHASE2_WINDOW_NAME, cv2.WINDOW_AUTOSIZE)
            cv2.imshow(PHASE2_WINDOW_NAME, preview)
            cv2.moveWindow(PHASE2_WINDOW_NAME, 1290, 275)
            PHASE2_WINDOW_PLACED = True
        else:
            cv2.imshow(PHASE2_WINDOW_NAME, preview)
        cv2.waitKey(1)
    except Exception as e:
        print(f"[PREVIEW WARN] Could not render MicroMate frame: {e}")


def preprocess_image_for_llm(base64_image: str) -> str:
    raw_bytes = base64.b64decode(base64_image)
    img = Image.open(io.BytesIO(raw_bytes))
    img = img.rotate(180)
    img.thumbnail((480, 360))

    gray = ImageOps.grayscale(img)
    contrasted = ImageOps.autocontrast(gray, cutoff=2)
    sharpened = ImageEnhance.Sharpness(contrasted).enhance(1.5)

    debug_path = os.path.join(OUTPUT_DIR, "latest_preprocessed.jpg")
    sharpened.save(debug_path, format="JPEG", quality=65)

    buf = io.BytesIO()
    sharpened.save(buf, format="JPEG", quality=65)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def query_vision_llm(base64_image: str, prompt: str = PROMPT) -> tuple[str | None, float]:
    processed_b64 = preprocess_image_for_llm(base64_image)

    payload = {
        "model": MODEL_NAME,
        "prompt": prompt,
        "images": [processed_b64],
        "stream": False,
        "think": False,
        "keep_alive": "30m",
        "options": {
            "num_predict": 64,
            "num_ctx": 4096,
            "temperature": 0.0,
        },
    }

    llm_start = time.perf_counter()

    try:
        response = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
    except requests.RequestException as e:
        print(f"[LLM ERROR] Could not reach Ollama at {OLLAMA_URL}: {e}")
        return None, time.perf_counter() - llm_start

    llm_elapsed = time.perf_counter() - llm_start

    if response.status_code == 200:
        try:
            data = response.json()
            reply = data.get("response", "").strip()
            if not reply and data.get("thinking"):
                out_tokens = data.get("eval_count", 0)
                reply = f"[EMPTY RESPONSE - thinking used {out_tokens} tokens]"
        except ValueError:
            chunks = [
                json.loads(line.strip()).get("response", "")
                for line in response.text.splitlines()
                if line.strip()
            ]
            reply = "".join(chunks).strip()
        return reply, llm_elapsed
    else:
        print(f"[LLM ERROR] Status {response.status_code}: {response.text}")
        return None, llm_elapsed


def run_autonomous_cook_cycle(ser: BTSerial, initial_cooked_sec: int = 0) -> tuple[str, int]:
    """
    Monitors the microwave countdown timer until door opens or cook finishes.
    Returns (new_door_state, cumulative_total_cooked_sec).
    """
    prev_read_sec: int | None = None
    prev_read_ts: float | None = None
    total_cooked_sec: int = initial_cooked_sec
    consecutive_blank_reads: int = 0
    consecutive_stalled_reads: int = 0
    consecutive_zero_reads: int = 0
    outlier_streak: int = 0
    empty_idle_start_ts: float | None = time.perf_counter()
    last_sent_relay: int = 1
    halfway_announced: bool = False
    spoken_alert_stage: str | None = None

    send_relay_command(ser, 1)
    ser.reset_input_buffer()

    print("\n--- Door Closed (1): Monitoring Microwave Display (Ctrl+C to abort) ---\n")

    while True:
        saw_open_signal = False
        while ser.in_waiting > 0:
            incoming = parse_door_line(ser.readline())
            if incoming == "0":
                saw_open_signal = True
            elif incoming == "1":
                saw_open_signal = False

        if saw_open_signal and confirm_door_open(ser):
            print("\n[DOOR] Door Opened (0) confirmed — stopping monitoring.\n")
            if last_sent_relay != 0:
                send_relay_command(ser, 0)
            return "0", total_cooked_sec

        try:
            b64_image = request_and_save_frame(ser)
        except TimeoutError as e:
            print(f"[CAM WARN] {e} — retrying...")
            continue
        except OSError as e:
            print(f"[CAM ERROR] Serial connection lost: {e}")
            raise

        if not b64_image:
            print("[WARN] Capture failed — retrying...\n")
            continue

        target_sec = get_target_seconds()

        if (
            not halfway_announced
            and target_sec > 0
            and total_cooked_sec >= (target_sec / 2.0)
        ):
            halfway_announced = True
            print(f"[HALFWAY] Reached halfway point ({total_cooked_sec}s / {target_sec}s).")
            if VOICE_AND_DIRECTIONS:
                speak_text(
                    f"{ACTIVE_FOOD_NAME} is halfway through cooking.",
                    blocking=False,
                )

        render_micromate_preview(
            base64_image=b64_image,
            timer_text="Querying LLM...",
            total_cooked_sec=total_cooked_sec,
            target_sec=target_sec,
            status_msg="Reading LCD display...",
            relay_state=last_sent_relay,
        )

        capture_ts = time.perf_counter()
        reply, response_time = query_vision_llm(b64_image)
        if reply is None:
            continue

        now_ts = capture_ts
        current_read_sec = parse_mmss(reply)
        step_lapsed: int | None = None
        idle_remaining_sec: float | None = None
        confirmed_zero_finish = False

        if current_read_sec is None:
            consecutive_blank_reads += 1
            consecutive_zero_reads = 0
            if total_cooked_sec == 0:
                if empty_idle_start_ts is None:
                    empty_idle_start_ts = now_ts
                idle_elapsed = now_ts - empty_idle_start_ts
                idle_remaining_sec = max(0.0, EMPTY_IDLE_TIMEOUT_SEC - idle_elapsed)
        else:
            consecutive_blank_reads = 0

            # PHASE A: Pre-start keypad entry (allow slow typing & upward digit changes)
            if total_cooked_sec == 0:
                if current_read_sec == 0:
                    if empty_idle_start_ts is None:
                        empty_idle_start_ts = now_ts
                    idle_elapsed = now_ts - empty_idle_start_ts
                    idle_remaining_sec = max(0.0, EMPTY_IDLE_TIMEOUT_SEC - idle_elapsed)
                    prev_read_sec = 0
                    prev_read_ts = now_ts
                else:
                    empty_idle_start_ts = None
                    if prev_read_sec is not None and prev_read_ts is not None and prev_read_sec > 0:
                        wall_dt = max(0.5, (now_ts - prev_read_ts) if prev_read_ts is not None else 0.5)
                        raw_drop = prev_read_sec - current_read_sec
                        if 0 < raw_drop <= (wall_dt + 2.5):
                            step_lapsed = raw_drop
                            total_cooked_sec += step_lapsed
                    prev_read_sec = current_read_sec
                    prev_read_ts = now_ts

            # PHASE B: Active cooking (wall-clock glare & upward-spike rejection)
            elif prev_read_sec is None:
                prev_read_sec = current_read_sec
                prev_read_ts = now_ts
            else:
                wall_dt = max(0.5, (now_ts - prev_read_ts) if prev_read_ts is not None else 0.5)
                max_plausible_drop = wall_dt + 2.5
                raw_drop = prev_read_sec - current_read_sec

                if current_read_sec == 0:
                    consecutive_zero_reads += 1
                    if prev_read_sec <= (wall_dt + 3.0) or consecutive_zero_reads >= 2:
                        step_lapsed = min(prev_read_sec, int(round(wall_dt)))
                        total_cooked_sec += max(0, step_lapsed)
                        prev_read_sec = 0
                        prev_read_ts = now_ts
                        if 0 < (target_sec - total_cooked_sec) <= 5:
                            total_cooked_sec = target_sec
                        confirmed_zero_finish = True
                    else:
                        print(
                            f"[GLARE FILTER] Ignored sudden 00:00 jump from {format_mmss(prev_read_sec)} "
                            f"(strike {consecutive_zero_reads}/2)."
                        )
                elif 0 < raw_drop <= max_plausible_drop:
                    consecutive_zero_reads = 0
                    outlier_streak = 0
                    step_lapsed = raw_drop
                    total_cooked_sec += step_lapsed
                    consecutive_stalled_reads = 0
                    prev_read_sec = current_read_sec
                    prev_read_ts = now_ts
                elif raw_drop == 0:
                    consecutive_zero_reads = 0
                    outlier_streak = 0
                    step_lapsed = 0
                    consecutive_stalled_reads += 1
                    prev_read_ts = now_ts
                else:
                    consecutive_zero_reads = 0
                    if current_read_sec > prev_read_sec:
                        if prev_read_sec <= 5 and current_read_sec >= 60:
                            step_lapsed = prev_read_sec
                            total_cooked_sec += max(0, step_lapsed)
                            if 0 < (target_sec - total_cooked_sec) <= 5:
                                total_cooked_sec = target_sec
                            prev_read_sec = 0
                            prev_read_ts = now_ts
                            confirmed_zero_finish = True
                            print(f"[END-OF-CYCLE RESET] Display reset ({format_mmss(current_read_sec)}) after countdown finish.")
                        else:
                            outlier_streak = 0
                            print(
                                f"[GLARE FILTER] Ignored upward glare spike {format_mmss(prev_read_sec)} -> "
                                f"{format_mmss(current_read_sec)} in {wall_dt:.1f}s."
                            )
                    else:
                        outlier_streak += 1
                        print(
                            f"[GLARE FILTER] Ignored implausible drop {format_mmss(prev_read_sec)} -> "
                            f"{format_mmss(current_read_sec)} in {wall_dt:.1f}s (strike {outlier_streak}/2)."
                        )
                        if outlier_streak >= 2:
                            resync_lapsed = min(raw_drop, max(1, int(round(wall_dt))))
                            total_cooked_sec += resync_lapsed
                            prev_read_sec = current_read_sec
                            prev_read_ts = now_ts
                            outlier_streak = 0
                            prev_read_ts = now_ts
                            outlier_streak = 0

        status_msg, relay_state = evaluate_cooking_status(
            total_cooked_sec=total_cooked_sec,
            target_sec=target_sec,
            current_read_sec=0 if confirmed_zero_finish else prev_read_sec,
            step_lapsed=step_lapsed,
            idle_remaining_sec=idle_remaining_sec,
        )

        if target_sec > 0 and total_cooked_sec >= target_sec:
            status_msg = "Target cook time reached - power OFF."
            relay_state = 0
            if last_sent_relay != 0:
                print(f"[RELAY TRACE] Switching OFF (0) at cooked={total_cooked_sec}s / target={target_sec}s")
                send_relay_command(ser, 0)
                last_sent_relay = 0
            render_micromate_preview(
                base64_image=b64_image,
                timer_text=reply,
                total_cooked_sec=total_cooked_sec,
                target_sec=target_sec,
                status_msg=status_msg,
                relay_state=0,
            )
            print(f"[RESPONSE TIME]       {response_time:.2f}s")
            print(f"[TIMER READING]       {reply}")
            print(f"[TOTAL COOKING TIME]  {format_mmss(total_cooked_sec)} ({total_cooked_sec}s)")
            print(f"[TARGET COOKING TIME] {format_mmss(target_sec)} ({target_sec}s)")
            print(f"[STATUS]              {status_msg}")
            print(f"[RELAY]               relay: 0\n")
            global LAST_PHASE2_BLANK_IMAGE
            LAST_PHASE2_BLANK_IMAGE = b64_image
            try:
                time.sleep(0.35)
                final_blank = request_and_save_frame(ser)
                if final_blank:
                    LAST_PHASE2_BLANK_IMAGE = final_blank
                    render_micromate_preview(
                        base64_image=LAST_PHASE2_BLANK_IMAGE,
                        timer_text="OFF",
                        total_cooked_sec=total_cooked_sec,
                        target_sec=target_sec,
                        status_msg="Cooking complete - power OFF.",
                        relay_state=0,
                    )
                    if SHOW_PHASE2_PREVIEW:
                        cv2.waitKey(1)
            except Exception as e:
                print(f"[CAM WARN] Final blank-screen capture skipped ({e}); using last frame.")

            if not VOICE_AND_DIRECTIONS:
                if spoken_alert_stage != "complete":
                    spoken_alert_stage = "complete"
            return "1", total_cooked_sec

        relay_state = 1
        if relay_state != last_sent_relay:
            send_relay_command(ser, relay_state)
            last_sent_relay = relay_state

        render_micromate_preview(
            base64_image=b64_image,
            timer_text=reply,
            total_cooked_sec=total_cooked_sec,
            target_sec=target_sec,
            status_msg=status_msg,
            relay_state=relay_state,
        )

        print(f"[RESPONSE TIME]       {response_time:.2f}s")
        print(f"[TIMER READING]       {reply}")
        print(f"[TOTAL COOKING TIME]  {format_mmss(total_cooked_sec)} ({total_cooked_sec}s)")
        print(f"[TARGET COOKING TIME] {format_mmss(target_sec)} ({target_sec}s)")
        print(f"[STATUS]              {status_msg}")
        print(f"[RELAY]               relay: {relay_state}\n")

        if total_cooked_sec == 0:
            if empty_idle_start_ts is not None:
                idle_elapsed = now_ts - empty_idle_start_ts
                if idle_elapsed >= EMPTY_IDLE_TIMEOUT_SEC:
                    if not globals().get("_time_reminder_spoken", False):
                        globals()["_time_reminder_spoken"] = True
                        print(f"\n[REMINDER] No time entered within {int(EMPTY_IDLE_TIMEOUT_SEC)}s. Reminding user and waiting another {int(EMPTY_IDLE_TIMEOUT_SEC)}s...")
                        say("Please enter the cooking time on the microwave.")
                        empty_idle_start_ts = time.monotonic()
                        continue
                    globals()["_time_reminder_spoken"] = False
                    print("Returning to idle.\n")
                    return "1", total_cooked_sec
        else:
            if consecutive_blank_reads >= MAX_BLANK_READS:
                print("[AUTO-STOP] Timer display went black (power cut). Ending cycle.\n")
                return "1", total_cooked_sec

            if confirmed_zero_finish:
                print("[AUTO-STOP] Timer reached 0. Ending cycle.\n")
                return "1", total_cooked_sec

            if consecutive_stalled_reads >= MAX_STALLED_READS:
                print(f"[AUTO-STOP] Timer unchanged for {MAX_STALLED_READS} consecutive reads. Ending cycle.\n")
                return "1", total_cooked_sec


def main() -> None:
    global ACTIVE_TARGET_SECONDS, ACTIVE_COOLDOWN_SECONDS, ACTIVE_FOOD_NAME, ACTIVE_PREP_STEPS, ACTIVE_POST_COOK_STEPS

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print(f"[MODE] VOICE_AND_DIRECTIONS = {VOICE_AND_DIRECTIONS}")

    listener = VoiceConfirmationListener()
    if VOICE_AND_DIRECTIONS:
        _ensure_tts_stream()

    # Pre-warm qwen3-vl:8b-instruct + vision projector with matching num_ctx=4096
    print(f"[LLM] Pre-warming {MODEL_NAME} on Ollama...")
    try:
        tiny_buf = io.BytesIO()
        Image.new("L", (16, 16), 0).save(tiny_buf, format="JPEG")
        tiny_b64 = base64.b64encode(tiny_buf.getvalue()).decode("utf-8")
        requests.post(
            OLLAMA_URL,
            json={
                "model": MODEL_NAME,
                "prompt": "hi",
                "images": [tiny_b64],
                "stream": False,
                "think": False,
                "keep_alive": "30m",
                "options": {"num_predict": 1, "num_ctx": 4096},
            },
            timeout=90.0,
        )
        print(f"[LLM] {MODEL_NAME} loaded and ready.")
    except requests.RequestException as e:
        print(f"[LLM WARN] Warm-up request failed ({e}); continuing anyway...")

    while True:
        # Reset per-meal globals before every turntable scan
        ACTIVE_TARGET_SECONDS = DEFAULT_TARGET_SECONDS
        ACTIVE_COOLDOWN_SECONDS = 0
        ACTIVE_FOOD_NAME = "your food"
        ACTIVE_PREP_STEPS = []
        ACTIVE_POST_COOK_STEPS = []

        # --- PHASE 1: Scan food on turntable and extract target time & steps ---
        # Safety: ensure microwave relay is OFF (0) before turntable scan in case previous run exited mid-cook
        try:
            with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=3.0) as init_ser:
                send_relay_command(init_ser, 0)
        except Exception as e:
            print(f"[RELAY INIT] Pre-scan relay reset skipped ({e}).")

        scan_result = scan_food_on_turntable(
            ollama_url=OLLAMA_URL,
            model_name=MODEL_NAME,
            show_preview=True,
        )
        if scan_result is not None:
            ACTIVE_TARGET_SECONDS = scan_result["target_sec"]
            raw_cooldown = int(scan_result.get("cooldown_sec") or 0)
            ACTIVE_COOLDOWN_SECONDS = raw_cooldown if raw_cooldown > 0 else 120
            ACTIVE_FOOD_NAME = scan_result.get("food_name", "your food")

            if "prep_steps" in scan_result:
                ACTIVE_PREP_STEPS = scan_result["prep_steps"]
                ACTIVE_POST_COOK_STEPS = scan_result.get("post_cook_steps", [])
            else:
                raw_steps = scan_result.get("steps", [])
                seen_mw = False
                for s in raw_steps:
                    sl = s.lower()
                    if any(k in sl for k in ("microwave", "cook on high", "heat on high")):
                        seen_mw = True
                        continue
                    if seen_mw or any(k in sl for k in ("wait 1", "wait one", "let stand", "cool", "hot")):
                        ACTIVE_POST_COOK_STEPS.append(s)
                    else:
                        ACTIVE_PREP_STEPS.append(s)

            print(f"[HANDOFF] Loaded food: {ACTIVE_FOOD_NAME} ({format_mmss(ACTIVE_TARGET_SECONDS)})")
            print(f"[HANDOFF] Cooldown time: {ACTIVE_COOLDOWN_SECONDS}s ({format_mmss(ACTIVE_COOLDOWN_SECONDS)})")
            if VOICE_AND_DIRECTIONS:
                print(f"[HANDOFF] Prep steps: {ACTIVE_PREP_STEPS}")
                print(f"[HANDOFF] Post-cook steps: {ACTIVE_POST_COOK_STEPS}\n")
            else:
                print("[HANDOFF] VOICE_AND_DIRECTIONS is False — skipping audio/step walkthrough.\n")
        else:
            print(f"[HANDOFF] Using default target cook time: {format_mmss(ACTIVE_TARGET_SECONDS)} ({ACTIVE_TARGET_SECONDS}s)\n")

        # --- Connect to MicroMate microwave hardware for Phases 1B, 2, and 3 ---
        print(f"=== Connecting to MicroMate Microwave Sensor on {BT_MAC} (channel {BT_CHANNEL}) ===")
        try:
            with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=TIMEOUT) as ser:
                ser.reset_input_buffer()
                ser.reset_output_buffer()
                send_relay_command(ser, 0)  # Always start Phase 1B with relay safely OFF

                door_tracker = {"state": None, "opened_for_placement": False, "closed_after_placement": False}

                if VOICE_AND_DIRECTIONS:
                    if scan_result is not None:
                        door_verified_closed = run_prep_and_microwave_placement(
                            food_name=ACTIVE_FOOD_NAME,
                            target_sec=ACTIVE_TARGET_SECONDS,
                            prep_steps=ACTIVE_PREP_STEPS,
                            listener=listener,
                            ser=ser,
                            door_tracker=door_tracker,
                        )
                    else:
                        speak_text(
                            f"Scan skipped. Place your food in the microwave, close the door, press clear or stop if needed, and set {format_spoken_duration(ACTIVE_TARGET_SECONDS)}.",
                            blocking=False,
                        )
                        door_verified_closed = False
                else:
                    door_verified_closed = False

                # --- PHASE 2: Microwave Display & Safety Monitoring ---
                print("=== PHASE 2: MicroMate Microwave Monitor Active ===")
                send_relay_command(ser, 1)
                door_state: str | None = "1" if door_verified_closed else door_tracker.get("state")
                has_seen_open: bool = False

                cumulative_cooked_sec = 0
                need_door_cycle = not door_verified_closed

                while True:
                    if not need_door_cycle:
                        door_state, cumulative_cooked_sec = run_autonomous_cook_cycle(
                            ser, initial_cooked_sec=cumulative_cooked_sec
                        )
                    else:
                        print("Waiting for microwave door open (0) -> close (1) to start timer monitor...\n")
                        while True:
                            if SHOW_PHASE2_PREVIEW:
                                cv2.waitKey(1)

                            if ser.in_waiting == 0:
                                time.sleep(0.02)
                                continue

                            raw_val = parse_door_line(ser.readline())
                            if raw_val is None:
                                continue

                            val = settle_door_state(ser, raw_val, settle_sec=DOOR_CLOSE_SETTLE_SEC)

                            if val == "0":
                                if door_state != "0":
                                    door_state = "0"
                                    has_seen_open = True
                                    print("[DOOR] Door Open (0) — ready! Close door (1) to start cooking monitor...\n")
                            elif val == "1":
                                if door_state != "1":
                                    door_state = "1"
                                    if not has_seen_open:
                                        print("[DOOR] Door Closed (1) detected on startup — open door (0) first to arm cycle.\n")
                                        continue
                                    door_state, cumulative_cooked_sec = run_autonomous_cook_cycle(
                                        ser, initial_cooked_sec=cumulative_cooked_sec
                                    )
                                    break

                    # Check if cooking stopped short of target time
                    if 0 < cumulative_cooked_sec < ACTIVE_TARGET_SECONDS:
                        remaining_sec = ACTIVE_TARGET_SECONDS - cumulative_cooked_sec
                        spoken_rem = format_spoken_duration(remaining_sec)
                        digits_rem = format_keypad_digits(remaining_sec)
                        print(
                            f"[UNDERCOOKED] Cooked {cumulative_cooked_sec}s / {ACTIVE_TARGET_SECONDS}s "
                            f"— {remaining_sec}s remaining."
                        )
                        if VOICE_AND_DIRECTIONS:
                            if door_state == "0":
                                speak_text(
                                    f"Your {ACTIVE_FOOD_NAME} has not cooked long enough yet. "
                                    f"It still needs {spoken_rem}. Close the microwave door, press {digits_rem}, and press Start.",
                                    blocking=False,
                                )
                                has_seen_open = True
                                need_door_cycle = True
                            else:
                                speak_text(
                                    f"Your {ACTIVE_FOOD_NAME} has not cooked long enough yet. "
                                    f"It still needs {spoken_rem}. Press clear or stop if needed, press {digits_rem}, and press Start.",
                                    blocking=False,
                                )
                                need_door_cycle = False
                        else:
                            need_door_cycle = (door_state == "0")
                            has_seen_open = (door_state == "0")
                        continue

                    if cumulative_cooked_sec >= ACTIVE_TARGET_SECONDS:
                        send_relay_command(ser, 0)
                        if VOICE_AND_DIRECTIONS:
                            run_post_cook_walkthrough(
                                food_name=ACTIVE_FOOD_NAME,
                                cooldown_sec=ACTIVE_COOLDOWN_SECONDS,
                                post_cook_steps=ACTIVE_POST_COOK_STEPS,
                                listener=listener,
                                ser=ser,
                                door_tracker=door_tracker,
                            )
                        break

            if SHOW_PHASE2_PREVIEW:
                try:
                    cv2.destroyWindow(PHASE2_WINDOW_NAME)
                    PHASE2_WINDOW_PLACED = False
                except cv2.error:
                    pass

            print("\n=== MEAL CYCLE COMPLETE — RETURNING TO TURNTABLE MONITOR ===\n")


        except OSError as exc:
            print(f"  [BT RECOVERY] Bluetooth drop during cycle ({exc}) — reconnecting on next loop...")
            time.sleep(1.0)
            continue
if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nMakiMate Operation Stopped.")
    finally:
     _shutdown_tts_stream()
     cv2.destroyAllWindows()