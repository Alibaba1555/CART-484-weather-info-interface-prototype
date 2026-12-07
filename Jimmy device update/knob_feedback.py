import os
os.environ["SDL_AUDIODRIVER"] = "pulseaudio"
import threading
import time
import math
import pygame

try:
    from controls import volume_pot, speed_pot
except Exception as error:  # knobs removed or not wired: buttons + website still work
    print("Knobs unavailable:", error, flush=True)
    volume_pot = speed_pot = None

# Small change required before playing a tick
CHANGE_THRESHOLD = 1500
SAMPLE_RATE = 22050  # Half the CPU load of 44100, plenty clear for UI ticks

# Match mono (channels=1) to our waveform generator and use a larger buffer (2048)
# so PipeWire/PulseAudio doesn't starve the Pi Zero W's single CPU core
pygame.mixer.pre_init(frequency=SAMPLE_RATE, size=-16, channels=1, buffer=2048)
pygame.mixer.init()

def make_tick(frequency=880, duration=0.03, volume=0.35):
    """Create a short mono sine-wave tick."""
    samples = int(SAMPLE_RATE * duration)
    wave = bytearray()

    for i in range(samples):
        value = int(
            volume
            * 32767
            * math.sin(2 * math.pi * frequency * i / SAMPLE_RATE)
        )
        wave += value.to_bytes(2, "little", signed=True)

    return pygame.mixer.Sound(buffer=bytes(wave))

# Pre-generate the sounds once at startup so turning the knobs uses almost 0% CPU
VOLUME_TICK = make_tick(frequency=880, volume=1.0)
SPEED_TICKS = [
    make_tick(frequency=500 + (i / 15) * 1200, volume=0.35)
    for i in range(16)
]

def start_knob_feedback(on_change=None):
    """on_change(kind, raw) is called when a knob moves ("volume" or "speed")."""
    if volume_pot is None:
        return
    thread = threading.Thread(target=_watch_knobs, args=(on_change,), daemon=True)
    thread.start()

def _watch_knobs(on_change=None):
    last_volume = volume_pot.value
    last_speed = speed_pot.value

    while True:
        current_volume = volume_pot.value
        current_speed = speed_pot.value

        # Volume knob: pitch stays the same, loudness changes
        if abs(current_volume - last_volume) >= CHANGE_THRESHOLD:
            level = current_volume / 65535
            VOLUME_TICK.set_volume(0.1 + level * 0.5)
            VOLUME_TICK.play()
            last_volume = current_volume
            if on_change:
                on_change("volume", current_volume)

        # Speed knob: loudness stays similar, pitch changes
        if abs(current_speed - last_speed) >= CHANGE_THRESHOLD:
            idx = min(15, max(0, int((current_speed / 65535) * 15)))
            SPEED_TICKS[idx].play()
            last_speed = current_speed
            if on_change:
                on_change("speed", current_speed)

        time.sleep(0.05)
