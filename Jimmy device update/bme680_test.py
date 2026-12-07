from gpiozero import Button
from signal import pause
import time
import board
import adafruit_bme680
import subprocess
from knob_feedback import start_knob_feedback, make_tick
import threading
from station_control import VoiceSettings, start_control_server

# Sensors
i2c = board.I2C()
bme680 = adafruit_bme680.Adafruit_BME680_I2C(i2c)

# Optional: improves altitude accuracy
bme680.sea_level_pressure = 1013.25

# Volume + speed: levels 1-10 shared with the website (default 10 = max).
# Website and knobs: the last change wins. Saved in voice_settings.json.
voice_settings = VoiceSettings()

#Start Knob Feedback script (turning a knob updates the shared settings)
start_knob_feedback(on_change=voice_settings.knob_changed)

#Speech Lock
speech_lock = threading.Lock()

def checkAirQuality(air):
    if air > 50000:
        return "excellente"
    elif air > 20000:
        return "bonne"
    elif air > 5000:
        return "moyenne"
    else:
        return "à surveiller"


#Preset Phrases


def sayText(text):
    if not speech_lock.acquire(blocking=False):
        return  # Ignore extra button presses while already speaking
    try:
        volume, ttsSpeed = voice_settings.espeak_args()

        espeak = subprocess.Popen(
            ["espeak-ng", "-v", "fr", "-s", str(ttsSpeed), "-a", str(volume), text, "--stdout"],
            stdout=subprocess.PIPE
        )
        subprocess.run(
            ["paplay"],
            stdin=espeak.stdout,
            timeout=20,
            check=True
        )
        espeak.stdout.close()
        espeak.wait(timeout=5)
    except Exception as e:
        print("Speech error:", e, flush=True)
    finally:
        speech_lock.release()



def get_live_reading(sensor_type):
    for attempt in range(3):
        try:
            if sensor_type == "temp":
                return f"La température est de {bme680.temperature:.1f} degrés Celsius."
            elif sensor_type == "humidity":
                return f"L’humidité est de {bme680.relative_humidity:.1f} pour cent."
            elif sensor_type == "pressure":
                return f"La pression atmosphérique est de {bme680.pressure * 0.1:.2f} kilopascals."
            elif sensor_type == "air":
                label = checkAirQuality(bme680.gas)
                return f"La qualité de l'air estimée est {label}."
        except Exception as e:
            print(f"Sensor read attempt {attempt + 1} error:", e, flush=True)
            time.sleep(0.15)
    return "Erreur de lecture du capteur, veuillez réessayer."



def displayTemperature():
    sayText(get_live_reading("temp"))

def displayHumidity():
    sayText(get_live_reading("humidity"))

def displayPressure():
    sayText(get_live_reading("pressure"))

def displayAir():
    sayText(get_live_reading("air"))


def sayVoiceTest():
    v = voice_settings.get()
    sayText(f"Test de la voix. Volume {v['volume_level']} sur 10. Vitesse {v['speed_level']} sur 10.")


def play_startup_jingle():
    notes = [523.25, 659.25, 783.99]  # C5 -> E5 -> G5 major chord
    for freq in notes:
        tone = make_tick(frequency=freq, duration=0.12, volume=0.35)
        tone.play()
        time.sleep(0.14)

# Buttons
button_temperature = Button(17, bounce_time=0.05)
button_humidity = Button(27, bounce_time=0.05)
button_pressure = Button(22, bounce_time=0.05)
button_gas = Button(23, bounce_time=0.05)

button_temperature.when_pressed = displayTemperature
button_humidity.when_pressed = displayHumidity
button_pressure.when_pressed = displayPressure
button_gas.when_pressed = displayAir


# Website -> station: the phone page asks this program to speak or change settings.
start_control_server(
    voice_settings,
    actions={
        "temperature": displayTemperature,
        "humidity": displayHumidity,
        "pressure": displayPressure,
        "air": displayAir,
        "test": sayVoiceTest,
    },
    is_speaking=speech_lock.locked,
)

play_startup_jingle()

pause()
