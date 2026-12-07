#!/usr/bin/env python3
import math
import os
import queue
import re
import struct
import subprocess
import threading
import time
from pathlib import Path

MODEL = Path.home() / ".local/share/piper/en_GB-jenny_dioco-medium.onnx"
PIPER = str(Path.home() / ".local/bin/piper")
SAMPLE_RATE = 22050


def configure_default_audio() -> None:
    target = os.environ.get("PIPEWIRE_NODE", "@DEFAULT_AUDIO_SINK@")
    subprocess.run(["wpctl", "set-mute", target, "0"], check=False)
    subprocess.run(["wpctl", "set-volume", target, "0.85"], check=False)

    try:
        info = subprocess.check_output(
            ["wpctl", "inspect", target],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        desc = re.search(r'node\.description\s*=\s*"([^"]+)"', info)
        nick = re.search(r'node\.nick\s*=\s*"([^"]+)"', info)
        name = (desc or nick).group(1) if (desc or nick) else target
        print(f"[AUDIO] Active output sink: {name} (85% volume)")
    except subprocess.CalledProcessError:
        print(f"[AUDIO] Using sink: {target}")


def main() -> None:
    configure_default_audio()

    # Single startup wake-up pulse (0.25s 45Hz + 0.05s silence)
    wake_samples = [
        int(400 * math.sin(2 * math.pi * 45 * i / SAMPLE_RATE))
        for i in range(int(SAMPLE_RATE * 0.25))
    ]
    startup_pulse = struct.pack(f"<{len(wake_samples)}h", *wake_samples) + (
        b"\x00\x00" * int(SAMPLE_RATE * 0.05)
    )

    speech_q: queue.Queue[bytes] = queue.Queue()
    playback_end_ts = 0.0
    # Exact 40ms of silence (882 samples @ 22050Hz) to match the 0.04s timeout without buffer creep
    keepalive_chunk = b"\x00\x00" * 882

    # 1. Keep Piper running persistently so the ONNX model stays loaded in RAM
    piper_proc = subprocess.Popen(
        [PIPER, "--model", str(MODEL), "--length_scale", "0.96", "--output-raw"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )

    # 2. Low-buffer aplay playback process
    aplay = subprocess.Popen(
        [
            "aplay",
            "-r", str(SAMPLE_RATE),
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

    def _piper_reader() -> None:
        while piper_proc.poll() is None:
            chunk = os.read(piper_proc.stdout.fileno(), 4096)
            if not chunk:
                break
            speech_q.put(chunk)

    def _audio_feeder() -> None:
        nonlocal playback_end_ts
        aplay.stdin.write(startup_pulse)
        aplay.stdin.flush()
        bytes_per_sec = SAMPLE_RATE * 2.0
        while aplay.poll() is None:
            try:
                pcm = speech_q.get(timeout=0.04)
                aplay.stdin.write(pcm)
                aplay.stdin.flush()
                now = time.monotonic()
                playback_end_ts = max(now, playback_end_ts) + (len(pcm) / bytes_per_sec)
            except queue.Empty:
                aplay.stdin.write(keepalive_chunk)
                aplay.stdin.flush()
            except BrokenPipeError:
                break

    threading.Thread(target=_piper_reader, daemon=True).start()
    threading.Thread(target=_audio_feeder, daemon=True).start()

    try:
        while True:
            txt = input("Say (q to quit): ").strip()
            if not txt:
                continue
            if txt.lower() in ("q", "quit"):
                break
            t0 = time.perf_counter()
            # Wake sleeping speaker amp after >=0.20s gap and always pad 180ms before sharp initial consonants
            if time.monotonic() > (playback_end_ts + 0.20):
                idle_wake = [
                    int(450 * math.sin(2 * math.pi * 45 * i / SAMPLE_RATE))
                    for i in range(int(SAMPLE_RATE * 0.35))
                ]
                wake_pulse = struct.pack(f"<{len(idle_wake)}h", *idle_wake) + (
                    b"\x00\x00" * int(SAMPLE_RATE * 0.18)
                )
                speech_q.put(wake_pulse)
            else:
                speech_q.put(b"\x00\x00" * int(SAMPLE_RATE * 0.18))

            piper_proc.stdin.write((txt + "\n").encode("utf-8"))
            piper_proc.stdin.flush()
            print(f"[TTS] Dispatched in {(time.perf_counter() - t0)*1000:.1f} ms")
    except (KeyboardInterrupt, EOFError):
        print()
    finally:
        piper_proc.terminate()
        aplay.terminate()
        piper_proc.wait(timeout=2)
        aplay.wait(timeout=2)


if __name__ == "__main__":
    main()
