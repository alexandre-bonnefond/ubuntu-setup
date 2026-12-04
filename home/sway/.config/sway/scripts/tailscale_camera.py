#!/usr/bin/env python3
"""Camera and microphone of a Tailscale peer, opened by the Camera entry of the Tailscale
menu (tailscale_menu.sh).

Usage: tailscale_camera.py NAME IP USER [TITLE]

The peer streams its camera and microphone through SSH with ffmpeg (MPEG-TS), the remote
ffmpeg is killed when the stream ends (it watches the stdin of ssh, closed then). Here a
second ffmpeg decodes it: the frames (PPM) to this window, the sound to PulseAudio. The
peer needs ffmpeg and an SSH server, this machine python3-gi and GTK 4 (no GStreamer).

The bar at the bottom lists the cameras and microphones of the peer, the ones picked are
saved in ~/.config/tailscale-menu.json (peers.NAME.camera and .microphone). There is no
terminal to type a password in: SSH needs a key, the window offers to set one up
(ssh-copy-id, in a kitty) when the peer asks for a password.

Record: the stream as received (no re-encoding) to ~/Videos, "TITLE camera DATE.mkv". It is
written as MPEG-TS while recording (readable even if this window dies), then remuxed to
Matroska. The camera and microphone cannot be switched while recording.

IR light: an IR camera does not light its emitter by itself (Windows drives it). For the
cameras of EMITTERS the peer sets it on just before ffmpeg starts (python3 on the peer),
and off when the stream ends. The IR light button turns it off (saved: .ir_light).

Keys: R: record, F or double click: fullscreen, Esc: leave it, Q: close.
"""

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

SETTINGS = os.path.expanduser("~/.config/tailscale-menu.json")
VIDEOS = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS) or os.path.expanduser("~/Videos")
TS_PACKET = 188  # bytes, a recording starts at a packet

# keys only (no terminal for a password), a new peer is trusted on first use
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new"]

# what the peer has, in one SSH call: "camera<TAB>DEVICE<TAB>description<TAB>USB id" per
# line, "microphone<TAB>SOURCE<TAB>description". The capture node of each camera (index 0,
# the others are metadata), named by its USB interface when it has one ("Integrated IR
# Camera", the kernel name is cut short). The PulseAudio sources that are not the monitor
# of an output.
DETECT = r"""
for d in /sys/class/video4linux/video*; do
  [ "$(cat "$d/index")" = 0 ] && printf "camera\t/dev/%s\t%s\t%s:%s\n" "${d##*/}" \
    "$(cat "$d/device/interface" 2>/dev/null || cat "$d/name")" \
    "$(cat "$d/device/../idVendor" 2>/dev/null)" "$(cat "$d/device/../idProduct" 2>/dev/null)"
done
ffmpeg -hide_banner -sources pulse 2>/dev/null | grep -v "\.monitor " | sed -n "s/^[* ] \([^ ]*\) \[\(.*\)\].*/microphone\t\1\t\2/p"
true
"""

# the IR emitter of the IR camera, by USB id: a UVC extension unit control (unit, selector)
# and its values on and off, comma-separated bytes. The control is applied when a stream
# starts: set while streaming, it waits for the next one.
EMITTERS = {
    # ThinkPad T14 Gen 4 (AMD), Syntek camera: [mode, power], mode 2 is on (1 is dimmer),
    # the camera caps the power at 25. Found by trying the controls of the IR interface:
    # the one of Windows Hello (unit 14 selector 6 = 1,3,3) lights every other frame, a
    # video flickers.
    "174f:11a8": {"unit": 13, "selector": 14, "on": "2,25", "off": "0,0"},
}

# sets a UVC extension unit control: python3 -c SET_CONTROL DEVICE UNIT SELECTOR BYTES
# (UVCIOC_CTRL_QUERY, query SET_CUR)
SET_CONTROL = """import ctypes as c, fcntl, os, sys
class Q(c.Structure): _fields_ = [("u", c.c_uint8), ("s", c.c_uint8), ("q", c.c_uint8), ("n", c.c_uint16), ("d", c.POINTER(c.c_uint8))]
v = [int(x) for x in sys.argv[4].split(",")]
fcntl.ioctl(os.open(sys.argv[1], os.O_RDWR), (3 << 30) | (c.sizeof(Q) << 16) | (ord("u") << 8) | 0x21,
            Q(int(sys.argv[2]), int(sys.argv[3]), 1, len(v), (c.c_uint8 * len(v))(*v)))
"""

CSS = b"""
.feed { background: black; }
.recording { color: #e5484d; }
.overlay-message { background: alpha(black, 0.6); color: white; padding: 12px 18px; border-radius: 8px; }
"""


# #{ settings, shared with tailscale_menu.sh


def load_settings():
    try:
        with open(SETTINGS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def peer_setting(name, key, default):
    value = load_settings().get("peers", {}).get(name, {}).get(key)
    return default if value is None or value == "" else value


def save_peer_setting(name, key, value):
    settings = load_settings()
    settings.setdefault("peers", {}).setdefault(name, {})[key] = value
    with open(SETTINGS + ".tmp", "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    os.replace(SETTINGS + ".tmp", SETTINGS)


# #}

# #{ the stream


def set_control(camera, emitter, state):
    """The shell command that sets the IR emitter of the camera on or off."""
    return (f"python3 -c {shlex.quote(SET_CONTROL)} {shlex.quote(camera)} {emitter['unit']} {emitter['selector']}"
            f" {emitter[state]} >/dev/null 2>&1")


def remote_command(camera, microphone, emitter=None):
    """The command run on the peer: ffmpeg to stdout, killed when stdin closes. With an
    emitter, it is lit before and turned off after."""
    ffmpeg = (
        "ffmpeg -nostdin -loglevel error"
        f" -f v4l2 -thread_queue_size 512 -framerate 15 -video_size 640x480 -i {shlex.quote(camera)}"
    )
    if microphone != "off":
        ffmpeg += f" -f pulse -thread_queue_size 512 -i {shlex.quote(microphone)} -c:a mp2 -b:a 128k -ar 44100"
    ffmpeg += " -c:v mpeg1video -b:v 800k -f mpegts -"
    # cameras that do not have 640x480 (an IR one: 640x360) get their own size
    command = f"exec 3<&0; {ffmpeg} </dev/null & p=$!; (cat <&3 >/dev/null; kill $p; sleep 1; kill -9 $p) >/dev/null 2>&1 & wait $p"
    if emitter:
        command = f"{set_control(camera, emitter, 'on')}; {command}; {set_control(camera, emitter, 'off')}"
    return command


def decode_command(name, sound):
    """The local ffmpeg: frames as PPM images on stdout, the sound to PulseAudio."""
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        # analysing 0.5 s of the stream instead of 5 (the start), less misses the sound
        "-fflags", "nobuffer", "-flags", "low_delay", "-analyzeduration", "500000", "-i", "pipe:0",
        "-map", "0:v:0", "-f", "image2pipe", "-c:v", "ppm", "-pix_fmt", "rgb24", "pipe:1",
    ]
    if sound:
        command += ["-map", "0:a:0", "-f", "pulse", "-name", "Tailscale camera", f"{name} microphone"]
    return command


class Stream:
    """ssh | (this) | ffmpeg: the stream goes through here to be recorded. The frames go to
    on_frame(width, height, rgb bytes), on_end(message) once when it stops by itself. Both
    are called from threads."""

    def __init__(self, name, target, camera, microphone, emitter, on_frame, on_end):
        self.stopped = False
        self.lock = threading.Lock()
        self.received = 0  # bytes
        self.recording = None  # the file, while recording
        self.skip = 0  # bytes to drop before the next packet starts
        self.ssh = subprocess.Popen(
            SSH + [target, remote_command(camera, microphone, emitter)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.decoder = subprocess.Popen(
            decode_command(name, microphone != "off"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.on_frame = on_frame
        self.on_end = on_end
        for work in (self._pump, self._read_frames, self._wait):
            threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        """From ssh to the decoder, and to the recording."""
        source = self.ssh.stdout.fileno()
        while chunk := os.read(source, 65536):
            with self.lock:
                if self.recording:
                    self._record(chunk)
                self.received += len(chunk)
            try:
                self.decoder.stdin.write(chunk)
                self.decoder.stdin.flush()
            except (OSError, ValueError):
                break
        try:
            self.decoder.stdin.close()
        except OSError:
            pass

    def _record(self, chunk):
        if self.skip:
            dropped = min(self.skip, len(chunk))
            chunk = chunk[dropped:]
            self.skip -= dropped
        try:
            self.recording.write(chunk)
        except OSError:  # disk full: stop, what is written stays
            self.recording.close()
            self.recording = None

    def start_recording(self, path):
        with self.lock:
            self.recording = open(path, "wb")
            self.skip = -self.received % TS_PACKET

    def stop_recording(self):
        """Fails when the recording had already stopped (disk full)."""
        with self.lock:
            recording, self.recording = self.recording, None
        if recording:
            recording.close()
        return recording is not None

    def _read_frames(self):
        out = self.decoder.stdout
        while True:
            # ffmpeg writes "P6\n<width> <height>\n255\n" then the pixels
            magic = out.readline()
            if magic.strip() != b"P6":
                return
            width, height = map(int, out.readline().split())
            out.readline()
            data = out.read(width * height * 3)
            if len(data) < width * height * 3:
                return
            if not self.stopped:
                self.on_frame(width, height, data)

    def _wait(self):
        ssh_error = self.ssh.stderr.read().decode(errors="replace").strip()
        self.ssh.wait()
        decoder_error = self.decoder.stderr.read().decode(errors="replace").strip()
        self.decoder.wait()
        if not self.stopped:
            self.on_end(ssh_error or decoder_error or "The stream ended")

    def stop(self):
        """Closing the stdin of ssh stops the remote ffmpeg, then the local processes."""
        self.stopped = True
        self.stop_recording()
        for close in (self.ssh.stdin.close, self.ssh.terminate, self.decoder.terminate):
            try:
                close()
            except OSError:
                pass


def finish_recording(ts, mkv):
    """Remuxes the MPEG-TS to Matroska and says where it is, in its own process: it goes on
    when the window closes."""
    shown = mkv.replace(os.path.expanduser("~"), "~", 1)
    script = (
        'if ffmpeg -nostdin -loglevel error -y -fflags +genpts -i "$1" -map 0 -c copy "$2"; then'
        '  rm -f "$1"; notify-send -u low "Camera" "Recording saved: $3";'
        ' else notify-send -u normal "Camera" "Recording kept as MPEG-TS: $1"; fi'
    )
    subprocess.Popen(["sh", "-c", script, "_", ts, mkv, shown], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# #}


class CameraWindow(Gtk.ApplicationWindow):

    def __init__(self, app, name, ip, user, title):
        super().__init__(application=app, title=f"{title}: camera", default_width=760, default_height=520)
        self.name = name
        self.ip = ip
        self.target = f"{user}@{ip}"
        self.stream = None
        self.pending = None  # the last frame not shown yet
        self.frames = 0
        self.fps = 0
        self.fps_time = time.monotonic()
        self.size = ""
        self.retries = 0
        self.camera = peer_setting(name, "camera", "/dev/video0")
        self.microphone = peer_setting(name, "microphone", "default")
        self.ir_light = peer_setting(name, "ir_light", True)
        self.ir_cameras = peer_setting(name, "ir_cameras", {})  # device: USB id, the IR cameras of EMITTERS
        self.stream_emitter = None  # the emitter the stream was started with
        self.detection = "to do"  # of the devices of the peer: to do, running, done
        self.devices = {"camera": [], "microphone": []}  # (value, label) per dropdown
        self.filling = False  # the dropdowns are refilled, not picked
        self.title = title
        self.record_path = None  # the MPEG-TS, while recording
        self.record_start = 0
        self.record_button_lock = False  # the button is set back, not clicked

        # the feed, a message over it (connecting, errors) with an optional button
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, hexpand=True, vexpand=True)
        self.picture.add_css_class("feed")
        self.message = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=60)
        self.message.add_css_class("overlay-message")
        self.key_button = Gtk.Button(label="Set up an SSH key", halign=Gtk.Align.CENTER, visible=False)
        self.key_button.connect("clicked", self.setup_key)
        message_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                              halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        message_box.append(self.message)
        message_box.append(self.key_button)
        self.message_box = message_box
        overlay = Gtk.Overlay(child=self.picture)
        overlay.add_overlay(message_box)

        # the bar: camera, microphone, state
        self.camera_dropdown = self.dropdown("camera")
        self.microphone_dropdown = self.dropdown("microphone")
        self.ir_button = Gtk.ToggleButton(label="IR light", active=self.ir_light, visible=False,
                                          tooltip_text="The IR emitter of the camera, lights what is near")
        self.ir_button.connect("toggled", self.ir_toggled)
        self.state = Gtk.Label(hexpand=True, xalign=1)
        self.state.add_css_class("dim-label")
        self.record_label = Gtk.Label(label="Record")
        record_content = Gtk.Box(spacing=6)
        record_content.append(Gtk.Image(icon_name="media-record-symbolic"))
        record_content.append(self.record_label)
        self.record_button = Gtk.ToggleButton(child=record_content, tooltip_text="Record (R), to ~/Videos")
        self.record_button.connect("toggled", self.record_toggled)
        fullscreen = Gtk.Button(icon_name="view-fullscreen-symbolic", tooltip_text="Fullscreen (F)")
        fullscreen.connect("clicked", lambda *_: self.toggle_fullscreen())
        bar = Gtk.Box(spacing=8, margin_top=6, margin_bottom=6, margin_start=8, margin_end=8)
        for widget in (Gtk.Label(label="Camera"), self.camera_dropdown,
                       Gtk.Label(label="Microphone", margin_start=8), self.microphone_dropdown,
                       self.ir_button, self.state, self.record_button, fullscreen):
            bar.append(widget)
        self.bar = bar

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(overlay)
        box.append(bar)
        self.set_child(box)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.key_pressed)
        self.add_controller(keys)
        clicks = Gtk.GestureClick()
        clicks.connect("pressed", lambda _, n, *__: n == 2 and self.toggle_fullscreen())
        self.picture.add_controller(clicks)
        self.connect("close-request", self.closing)

        self.fill_dropdowns()
        self.start()
        GLib.timeout_add_seconds(1, self.update_state)

    # #{ dropdowns

    def dropdown(self, kind):
        dropdown = Gtk.DropDown.new_from_strings([])
        dropdown.connect("notify::selected", self.picked, kind)
        return dropdown

    def fill_dropdowns(self):
        """The devices found, plus the ones of the settings when not found."""
        self.filling = True
        for kind, dropdown, current in (("camera", self.camera_dropdown, self.camera),
                                        ("microphone", self.microphone_dropdown, self.microphone)):
            items = list(self.devices[kind])
            if kind == "microphone":
                items = [("default", "Default")] + items + [("off", "Off (no sound)")]
            if current not in [value for value, _ in items]:
                items.append((current, current))
            self.devices[kind] = [item for item in items if item[0] not in ("default", "off")]
            dropdown.items = items
            dropdown.set_model(Gtk.StringList.new([label for _, label in items]))
            dropdown.set_selected([value for value, _ in items].index(current))
        self.filling = False

    def detect(self):
        """Lists the devices of the peer once the stream started (or failed), not with it: two
        SSH logins at once can fail, an agent unlocking the key (gcr-ssh-agent at the first
        use after login) lets one through. Tried again at the next start when it fails."""
        if self.detection == "to do":
            self.detection = "running"
            threading.Thread(target=self.detect_devices, daemon=True).start()

    def detect_devices(self):
        try:
            out = subprocess.run(SSH + [self.target, DETECT], capture_output=True, text=True, timeout=15).stdout
        except subprocess.TimeoutExpired:
            out = ""
        found = {"camera": [], "microphone": []}
        ir_cameras = {}
        for line in out.splitlines():
            kind, value, label, usb = (line.split("\t") + ["", "", ""])[:4]
            if kind in found:
                found[kind].append((value, f"{label}  ({value})" if kind == "camera" else label))
            if kind == "camera" and usb in EMITTERS and "IR" in label.split():
                ir_cameras[value] = usb
        if found["camera"] or found["microphone"]:
            GLib.idle_add(self.devices_found, found, ir_cameras)
        else:
            GLib.idle_add(setattr, self, "detection", "to do")

    def devices_found(self, found, ir_cameras):
        self.detection = "done"
        self.devices = found
        self.fill_dropdowns()
        if ir_cameras != self.ir_cameras:
            self.ir_cameras = ir_cameras
            save_peer_setting(self.name, "ir_cameras", ir_cameras)
            # the stream started without knowing the camera has an emitter (first time)
            if self.emitter() != self.stream_emitter and not self.record_path:
                self.start()
        self.ir_button.set_visible(self.camera in self.ir_cameras)

    def emitter(self):
        """The emitter to light for the camera picked, None when it has none or is off."""
        if self.ir_light and self.camera in self.ir_cameras:
            return EMITTERS[self.ir_cameras[self.camera]]
        return None

    def ir_toggled(self, button):
        if button.get_active() == self.ir_light:
            return
        self.ir_light = button.get_active()
        save_peer_setting(self.name, "ir_light", self.ir_light)
        self.retries = 0
        self.start()

    def picked(self, dropdown, _param, kind):
        if self.filling or dropdown.get_selected() == Gtk.INVALID_LIST_POSITION:
            return
        value = dropdown.items[dropdown.get_selected()][0]
        if value == getattr(self, kind):
            return
        setattr(self, kind, value)
        save_peer_setting(self.name, kind, value)
        self.ir_button.set_visible(self.camera in self.ir_cameras)
        self.retries = 0
        self.start()

    # #}

    # #{ the stream

    def start(self):
        self.stop_recording()
        if self.stream:
            self.stream.stop()
        self.show_message("Connecting to the camera...")
        self.size = ""
        self.started = time.monotonic()
        self.stream_emitter = self.emitter()
        self.ir_button.set_visible(self.camera in self.ir_cameras)
        self.stream = Stream(self.name, self.target, self.camera, self.microphone, self.stream_emitter,
                             self.frame_received, self.ended)

    def frame_received(self, width, height, data):
        """From the reading thread: only the last frame waits to be shown."""
        first = self.pending is None
        self.pending = (self.stream, width, height, data)
        if first:
            GLib.idle_add(self.show_frame)

    def show_frame(self):
        if self.pending is None:
            return False
        stream, width, height, data = self.pending
        self.pending = None
        if stream is not self.stream:
            return False
        texture = Gdk.MemoryTexture.new(width, height, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(data), width * 3)
        self.picture.set_paintable(texture)
        if not self.size:
            self.message_box.set_visible(False)
            self.detect()
        self.size = f"{width}×{height}"
        self.frames += 1
        return False

    def ended(self, error):
        GLib.idle_add(self.stream_ended, error)

    def stream_ended(self, error):
        self.stop_recording()
        self.detect()  # to pick another camera when this one fails
        lines = [line for line in error.splitlines() if line.strip()]
        error = lines[-1] if lines else error
        # the previous ffmpeg may still hold the camera for a second after a switch
        if "busy" in error.lower() and self.retries < 3 and time.monotonic() - self.started < 5:
            self.retries += 1
            GLib.timeout_add(1000, lambda: self.start() or False)
            return
        self.size = ""
        if "Permission denied" in error:
            self.show_message(f"{self.target} asks for a password, this window can only use an SSH key.\n"
                              f"Set one up once (ssh-copy-id), then the camera opens.", key_button=True)
        elif "busy" in error.lower():
            self.show_message(f"The camera of {self.name} is used by another application\n{error}")
        else:
            self.show_message(f"The stream stopped:\n{error}")

    def show_message(self, text, key_button=False):
        self.message.set_text(text)
        self.key_button.set_visible(key_button)
        self.message_box.set_visible(True)

    def update_state(self):
        now = time.monotonic()
        self.fps = round(self.frames / (now - self.fps_time))
        self.frames = 0
        self.fps_time = now
        self.update_record_label()
        if self.size:
            sound = "no sound" if self.microphone == "off" else "sound"
            self.state.set_text(f"{self.size}  ·  {self.fps} fps  ·  {sound}")
        else:
            self.state.set_text("")
        return True

    def setup_key(self, *_):
        """ssh-copy-id in a kitty (it asks for the password), the stream restarts after."""
        self.show_message("Type the password in the terminal, the camera opens after")
        terminal = subprocess.Popen(["kitty", "--title", f"SSH key for {self.name}", "bash", "-c",
                                     f"ssh-copy-id {shlex.quote(self.target)} || read -rsn1 -p 'Failed, press a key to close'"])

        def wait():
            terminal.wait()
            GLib.idle_add(self.start)

        threading.Thread(target=wait, daemon=True).start()

    # #}

    # #{ recording

    def record_toggled(self, button):
        if self.record_button_lock:
            return
        if button.get_active():
            self.start_recording()
        else:
            self.stop_recording()

    def set_record_button(self, active):
        self.record_button_lock = True
        self.record_button.set_active(active)
        self.record_button_lock = False

    def start_recording(self):
        if not self.size:  # nothing streamed yet
            self.set_record_button(False)
            return
        os.makedirs(VIDEOS, exist_ok=True)
        name = f"{self.title} camera {time.strftime('%Y-%m-%d %H-%M-%S')}".replace("/", "-")
        self.record_path = os.path.join(VIDEOS, name + ".ts")
        try:
            self.stream.start_recording(self.record_path)
        except OSError as error:
            self.record_path = None
            self.set_record_button(False)
            self.show_message(f"Cannot record: {error}")
            return
        self.record_start = time.monotonic()
        self.record_button.add_css_class("recording")
        for widget in (self.camera_dropdown, self.microphone_dropdown, self.ir_button):
            widget.set_sensitive(False)
        self.set_title(f"● {self.title}: camera")
        self.update_record_label()

    def stop_recording(self):
        """Saves what was recorded (also when the stream ended or the window closes)."""
        if not self.record_path:
            return
        if self.stream:
            self.stream.stop_recording()
        finish_recording(self.record_path, self.record_path[:-3] + ".mkv")
        self.record_path = None
        self.set_record_button(False)
        self.record_button.remove_css_class("recording")
        self.record_label.set_text("Record")
        for widget in (self.camera_dropdown, self.microphone_dropdown, self.ir_button):
            widget.set_sensitive(True)
        self.set_title(f"{self.title}: camera")

    def update_record_label(self):
        if self.record_path:
            seconds = int(time.monotonic() - self.record_start)
            self.record_label.set_text(f"{seconds // 60}:{seconds % 60:02d}")
            # the recording stopped by itself (disk full)
            if self.stream and not self.stream.recording:
                self.stop_recording()
                self.show_message("The recording stopped: the disk is full?")

    # #}

    def toggle_fullscreen(self):
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()
        return True

    def key_pressed(self, _controller, keyval, _keycode, _state):
        key = Gdk.keyval_name(keyval).lower()
        if key == "f":
            return self.toggle_fullscreen()
        if key == "r":
            self.record_button.set_active(not self.record_button.get_active())
            return True
        if key == "escape" and self.is_fullscreen():
            self.unfullscreen()
            return True
        if key == "q":
            self.close()
            return True
        return False

    def closing(self, *_):
        self.stop_recording()
        if self.stream:
            self.stream.stop()
        return False


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    name, ip, user = sys.argv[1:4]
    title = sys.argv[4] if len(sys.argv) > 4 else name

    # one window per peer, several can be open
    app = Gtk.Application(application_id="dev.ubuntu_setup.TailscaleCamera", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        CameraWindow(app, name, ip, user, title).present()

    app.connect("activate", activate)
    # closing the window stops the stream, also on Ctrl+C or a kill
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: any(w.close() for w in app.get_windows()))
    app.run([sys.argv[0]])


if __name__ == "__main__":
    main()
