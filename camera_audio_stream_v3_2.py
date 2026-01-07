# camera_audio_stream_v3_2.py
# ============================================
# BotManu V3.2 - Two-Way Audio + Video + Control + Return-to-Position
# NEW: Automatic return-to-position on disconnect + movement history
# ============================================

import base64
import queue
import time
import threading
import atexit
import cv2
import numpy as np
import pyaudio
import serial
from flask import Flask, Response, render_template_string, request
from flask_socketio import SocketIO
from datetime import datetime

# ===== SETTINGS =====
AUDIO_SAMPLE_RATE = 16000
AUDIO_CHUNK_SIZE = 1024
AUDIO_FORMAT = pyaudio.paInt16
AUDIO_CHANNELS = 1

FORCE_MIC_DEVICE_INDEX = None

# Arduino
ARDUINO_PORT = "/dev/ttyACM0"
ARDUINO_BAUD = 9600

# Flask + SocketIO
app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# ===== MOVEMENT HISTORY TRACKING =====
class MovementHistory:
    def __init__(self):
        self.history = []  # List of (command, duration, timestamp)
        self.current_command = None
        self.command_start_time = None
        self.is_returning = False
        self.return_thread = None
        self.lock = threading.Lock()

    def start_command(self, cmd):
        """Record the start of a movement command"""
        with self.lock:
            if self.is_returning:
                return  # Don't record during return

            # If there's a current command, finalize it first
            if self.current_command and self.current_command != 'S':
                self._finalize_current_command()

            # Start new command (only if it's a movement command)
            if cmd in ['F', 'B', 'L', 'R']:
                self.current_command = cmd
                self.command_start_time = time.time()
                print(f"📝 Started recording: {cmd}")

    def _finalize_current_command(self):
        """Finalize the current command and add to history"""
        if self.current_command and self.command_start_time:
            duration = time.time() - self.command_start_time
            if duration > 0.1:  # Only record movements > 100ms
                self.history.append({
                    'command': self.current_command,
                    'duration': duration,
                    'timestamp': datetime.now().isoformat()
                })
                print(f"✅ Recorded: {self.current_command} for {duration:.2f}s (Total moves: {len(self.history)})")
            self.current_command = None
            self.command_start_time = None

    def stop_command(self):
        """Stop the current command"""
        with self.lock:
            if not self.is_returning:
                self._finalize_current_command()

    def get_reverse_command(self, cmd):
        """Get the reverse of a movement command"""
        reverse_map = {
            'F': 'B',  # Forward -> Backward
            'B': 'F',  # Backward -> Forward
            'L': 'R',  # Left -> Right
            'R': 'L'   # Right -> Left
        }
        return reverse_map.get(cmd, 'S')

    def return_to_start(self, send_command_func):
        """Execute return-to-start sequence"""
        with self.lock:
            if self.is_returning:
                print("⚠️ Already returning to start")
                return

            if not self.history:
                print("ℹ️ No movement history to reverse")
                return

            self.is_returning = True
            # Finalize any ongoing command
            self._finalize_current_command()

        def _return_sequence():
            try:
                print(f"\n🔄 RETURN TO START - Reversing {len(self.history)} movements")

                # Reverse the history and execute
                for i, move in enumerate(reversed(self.history)):
                    reverse_cmd = self.get_reverse_command(move['command'])
                    duration = move['duration']

                    print(f"  [{i+1}/{len(self.history)}] {reverse_cmd} for {duration:.2f}s (was: {move['command']})")

                    # Send reverse command
                    send_command_func(reverse_cmd)

                    # Wait for the duration
                    time.sleep(duration)

                    # Stop
                    send_command_func('S')
                    time.sleep(0.1)  # Small pause between movements

                print("✅ RETURN TO START COMPLETE\n")

                # Clear history after successful return
                with self.lock:
                    self.history.clear()
                    self.is_returning = False

                # Notify client
                socketio.emit('return_complete', {'success': True})

            except Exception as e:
                print(f"❌ Return sequence error: {e}")
                with self.lock:
                    self.is_returning = False
                socketio.emit('return_complete', {'success': False, 'error': str(e)})

        # Start return sequence in a separate thread
        self.return_thread = threading.Thread(target=_return_sequence, daemon=True)
        self.return_thread.start()

    def clear_history(self):
        """Clear movement history"""
        with self.lock:
            self.history.clear()
            self.current_command = None
            self.command_start_time = None
            print("🗑️ Movement history cleared")

    def get_history_summary(self):
        """Get a summary of the movement history"""
        with self.lock:
            return {
                'total_moves': len(self.history),
                'is_returning': self.is_returning,
                'current_command': self.current_command,
                'history': self.history.copy()
            }

# Create movement history instance
movement_history = MovementHistory()

# ===== CLIENT CONNECTION TRACKING =====
connected_clients = set()
client_lock = threading.Lock()

@socketio.on('connect')
def handle_connect():
    client_id = request.sid
    with client_lock:
        connected_clients.add(client_id)
    print(f"✅ Client connected: {client_id} (Total: {len(connected_clients)})")

@socketio.on('disconnect')
def handle_disconnect():
    client_id = request.sid
    with client_lock:
        if client_id in connected_clients:
            connected_clients.remove(client_id)

    print(f"❌ Client disconnected: {client_id} (Remaining: {len(connected_clients)})")

    # If no more clients, trigger return to start
    with client_lock:
        if len(connected_clients) == 0:
            print("🚨 ALL CLIENTS DISCONNECTED - INITIATING RETURN TO START")
            # Stop any current movement first
            send_to_arduino('S')
            time.sleep(0.2)
            # Start return sequence
            movement_history.return_to_start(send_to_arduino)

# ===== INIT HARDWARE =====
camera = cv2.VideoCapture(0)
camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

# Arduino
arduino = None
try:
    arduino = serial.Serial(ARDUINO_PORT, ARDUINO_BAUD, timeout=1)
    time.sleep(2)
    print("✅ Arduino connected on", ARDUINO_PORT)
except Exception as e:
    print("⚠️ Arduino not connected:", e)
    arduino = None

def send_to_arduino(cmd):
    if arduino and arduino.is_open:
        try:
            arduino.write(cmd.encode())
            arduino.flush()
        except Exception as e:
            print("❌ Arduino send error:", e)

# ===== AUDIO =====
pa = pyaudio.PyAudio()
speaker_queue = queue.Queue(maxsize=50)
playback_buffer = bytearray()
camera_mic_muted = False
browser_audio_enabled = True

def find_audio_devices():
    mic_index = None
    speaker_index = None
    for i in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(i)
        name = info['name'].lower()
        in_ch = int(info['maxInputChannels'])
        out_ch = int(info['maxOutputChannels'])
        print(f"[{i}] {info['name']} (in:{in_ch}, out:{out_ch})")

        if mic_index is None and in_ch > 0 and ("xjs" in name or "usb audio" in name or "camera" in name):
            mic_index = i

        if speaker_index is None and out_ch > 0 and any(k in name for k in ["pulse", "bluetooth", "bluez", "a2dp", "speaker"]):
            speaker_index = i

    return mic_index, speaker_index

detected_mic_idx, detected_speaker_idx = find_audio_devices()

if FORCE_MIC_DEVICE_INDEX is not None:
    MIC_DEVICE_INDEX = FORCE_MIC_DEVICE_INDEX
else:
    MIC_DEVICE_INDEX = detected_mic_idx if detected_mic_idx is not None else None

SPEAKER_DEVICE_INDEX = detected_speaker_idx if detected_speaker_idx is not None else None

print(f"\n🎙 Selected Mic device index: {MIC_DEVICE_INDEX}")
print(f"🔊 Selected Speaker device index: {SPEAKER_DEVICE_INDEX}")
print(f"🎵 Sample rate: {AUDIO_SAMPLE_RATE} Hz\n")

def mic_callback(in_data, frame_count, time_info, status):
    global camera_mic_muted
    try:
        if camera_mic_muted:
            silence = b'\x00' * len(in_data)
            encoded = base64.b64encode(silence).decode('utf-8')
        else:
            encoded = base64.b64encode(in_data).decode('utf-8')
        socketio.emit('audio_from_pi', encoded)
    except Exception as e:
        print("❌ mic_callback error:", e)
    return (None, pyaudio.paContinue)

def start_mic_stream():
    if MIC_DEVICE_INDEX is None:
        print("⚠️ No input device index found for mic.")
        return
    try:
        stream = pa.open(
            format=AUDIO_FORMAT,
            channels=AUDIO_CHANNELS,
            rate=AUDIO_SAMPLE_RATE,
            input=True,
            input_device_index=MIC_DEVICE_INDEX,
            frames_per_buffer=AUDIO_CHUNK_SIZE,
            stream_callback=mic_callback
        )
        stream.start_stream()
        print("🎙 Mic stream started.")
        while stream.is_active():
            time.sleep(0.1)
    except Exception as e:
        print("❌ Mic stream error:", e)

def speaker_callback(in_data, frame_count, time_info, status):
    global playback_buffer
    bytes_needed = frame_count * 2

    while len(playback_buffer) < bytes_needed and not speaker_queue.empty():
        try:
            chunk = speaker_queue.get_nowait()
            playback_buffer.extend(chunk)
        except queue.Empty:
            break

    if len(playback_buffer) >= bytes_needed:
        out = bytes(playback_buffer[:bytes_needed])
        playback_buffer = playback_buffer[bytes_needed:]
    else:
        out = bytes(playback_buffer) + b'\x00' * (bytes_needed - len(playback_buffer))
        playback_buffer = bytearray()
    return (out, pyaudio.paContinue)

def start_speaker_stream():
    try:
        stream = pa.open(
            format=AUDIO_FORMAT,
            channels=AUDIO_CHANNELS,
            rate=AUDIO_SAMPLE_RATE,
            output=True,
            output_device_index=SPEAKER_DEVICE_INDEX,
            frames_per_buffer=AUDIO_CHUNK_SIZE,
            stream_callback=speaker_callback
        )
        stream.start_stream()
        print("🔊 Speaker stream started.")
        while stream.is_active():
            time.sleep(0.1)
    except Exception as e:
        print("❌ Speaker stream error:", e)

@socketio.on("audio_from_browser")
def handle_audio_from_browser(data):
    global browser_audio_enabled
    if not browser_audio_enabled:
        return
    try:
        decoded = base64.b64decode(data)
        if speaker_queue.qsize() > 40:
            try:
                speaker_queue.get_nowait()
            except queue.Empty:
                pass
        speaker_queue.put(decoded)
    except Exception as e:
        print("❌ audio_from_browser decode error:", e)

@socketio.on("toggle_camera_mic")
def handle_toggle_camera_mic(state):
    global camera_mic_muted
    camera_mic_muted = bool(state)
    socketio.emit("camera_mic_status", {"muted": camera_mic_muted})

@socketio.on("command")
def handle_command(cmd):
    print("🎮 Received:", cmd)
    if cmd in ['F','B','L','R','S']:
        # Record movement in history
        if cmd == 'S':
            movement_history.stop_command()
        else:
            movement_history.start_command(cmd)

        # Send to Arduino
        send_to_arduino(cmd)

@socketio.on("go_back")
def handle_go_back():
    print("⬅ GO BACK triggered — initiating return to start")
    send_to_arduino('S')  # Stop current movement first
    time.sleep(0.2)
    movement_history.return_to_start(send_to_arduino)

@socketio.on("get_history")
def handle_get_history():
    """Send movement history to client"""
    summary = movement_history.get_history_summary()
    socketio.emit('history_update', summary)

@socketio.on("clear_history")
def handle_clear_history():
    """Clear movement history"""
    movement_history.clear_history()
    socketio.emit('history_cleared', {'success': True})

def generate_video():
    while True:
        ret, frame = camera.read()
        if not ret:
            time.sleep(0.05)
            continue
        _, buffer = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buffer.tobytes() + b"\r\n")

@app.route("/video_feed")
def video_feed():
    return Response(generate_video(), mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/")
def index():
    with open("templates/index.html", "r", encoding="utf-8") as f:
        return f.read()

def cleanup():
    print("🧹 Cleaning up...")
    try:
        if arduino and arduino.is_open:
            arduino.write(b'S')
            time.sleep(0.05)
            arduino.close()
    except:
        pass
    try:
        camera.release()
    except:
        pass
    try:
        pa.terminate()
    except:
        pass

atexit.register(cleanup)

if __name__ == "__main__":
    print("\n=== BotManu V3.2 - Return-to-Position System ===\n")
    threading.Thread(target=start_mic_stream, daemon=True).start()
    threading.Thread(target=start_speaker_stream, daemon=True).start()

    print("🚀 Server: http://0.0.0.0:5000")
    print("📝 Movement tracking: ENABLED")
    print("🔄 Auto-return on disconnect: ENABLED")
    socketio.run(app, host="0.0.0.0", port=5000, debug=False)