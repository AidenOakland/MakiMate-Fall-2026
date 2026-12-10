import socket
import cv2
import numpy as np
import time

BT_MAC = "88:A2:9E:5A:BF:19"
BT_CHANNEL = 1
TIMEOUT = 2.0
MAX_TIMEOUTS = 2


class BTSerial:
    def __init__(self, mac, channel=1, timeout=2.0):
        self.mac = mac
        self.channel = channel
        self.timeout = timeout
        self.sock = None
        self.connect()

    def connect(self):
        self.close()
        while True:
            try:
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                s.settimeout(self.timeout)
                s.connect((self.mac, self.channel))
                self.sock = s
                print(f"Connected to {self.mac} on channel {self.channel}")
                return
            except OSError as e:
                print(f"BT connect failed ({e}), retrying in 1s...")
                time.sleep(1.0)

    def write(self, data):
        try:
            self.sock.sendall(data)
        except OSError as e:
            print(f"Write error ({e}). Reconnecting...")
            self.connect()
            self.sock.sendall(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        if not self.sock:
            return
        try:
            self.sock.setblocking(False)
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
        except (BlockingIOError, OSError):
            pass
        finally:
            if self.sock:
                self.sock.settimeout(self.timeout)

    def reset_output_buffer(self):
        pass

    def readline(self):
        buf = bytearray()
        while True:
            try:
                ch = self.sock.recv(1)
                if not ch:
                    print("Connection closed by Pico. Reconnecting...")
                    self.connect()
                    return b""
                buf.extend(ch)
                if ch == b"\n":
                    return bytes(buf)
            except socket.timeout:
                return bytes(buf)
            except OSError as e:
                print(f"Read error ({e}). Reconnecting...")
                self.connect()
                return b""

    def read(self, size):
        try:
            data = self.sock.recv(size)
            if not data:
                print("Connection closed by Pico. Reconnecting...")
                self.connect()
                return b""
            return data
        except socket.timeout:
            return b""
        except OSError as e:
            print(f"Read error ({e}). Reconnecting...")
            self.connect()
            return b""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


print(f"Connecting to {BT_MAC} (channel {BT_CHANNEL})...")
ser = BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=TIMEOUT)

ser.reset_input_buffer()
ser.reset_output_buffer()

print("Connection established. Starting Call-and-Response stream...")
consecutive_timeouts = 0

while True:
    try:
        start_time = time.perf_counter()

        ser.reset_input_buffer()
        ser.write(b'R')
        ser.flush()

        line = ser.readline().decode('utf-8', errors='ignore').strip()

        if not line:
            consecutive_timeouts += 1
            print(f"No header received (timeout {consecutive_timeouts}/{MAX_TIMEOUTS})")
            if consecutive_timeouts >= MAX_TIMEOUTS:
                print("Link stalled. Forcing reconnect...")
                ser.connect()
                consecutive_timeouts = 0
            continue

        consecutive_timeouts = 0

        if line.startswith("IMG_START:"):
            try:
                parts = line.split("IMG_START:")[1].split(",")
                img_id = int(parts[0])
                length = int(parts[1])
            except (IndexError, ValueError):
                print(f"Malformed header received: {line}")
                continue

            img_data = bytearray()
            while len(img_data) < length:
                chunk = ser.read(length - len(img_data))
                if not chunk:
                    print("Timeout while reading payload. Re-syncing...")
                    break
                img_data.extend(chunk)

            if len(img_data) == length:
                np_arr = np.frombuffer(img_data, np.uint8)
                frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

                if frame is not None:
                    latency = int((time.perf_counter() - start_time) * 1000)
                    print(f"VALID Packet #{img_id} | Size: {length} B | Latency: {latency} ms")

                    cv2.imshow("MicroMate Live Feed", frame)

                    if cv2.waitKey(1) & 0xFF == ord('q'):
                        print("Exiting stream...")
                        break
                else:
                    print(f"Packet #{img_id} failed to decode (corrupted JPEG).")
            else:
                print(f"Incomplete payload for packet #{img_id}. Got {len(img_data)}/{length} bytes.")
        else:
            print(f"Unexpected line: {line}")

    except KeyboardInterrupt:
        print("\nStream stopped by user.")
        break
    except Exception as e:
        print(f"Unexpected error: {e}")
        break

cv2.destroyAllWindows()
ser.close()
