# Website ⇄ station voice — update for Jimmy

Jérôme can now use the phone page for the same 4 actions as the physical buttons
and to change volume / speed. **Physical buttons and knobs keep working.**

## What changed in `~/bme680/`

| File | Change |
|---|---|
| `station_control.py` | **New.** Shared volume/speed settings (levels 1–10, saved in `voice_settings.json`) and a small control server on `127.0.0.1:8424` (local only, not reachable from the phone directly). |
| `bme680_test.py` | Uses the shared settings instead of reading the knobs directly; starts the control server; adds a "Tester la voix" phrase; paplay timeout 10 s → 20 s. |
| `knob_feedback.py` | Turning a knob now also updates the shared settings. If the knobs are removed / not wired, the program still starts. |

Nothing changed in `controls.py`, `sensor.py` or the button pins (17, 27, 22, 23).

## How it works

- The **button program owns the speaker**. The website (Tianshun's `webapp.py`) never plays sound;
  it sends a request like `{"cmd": "say", "what": "temperature"}` to port 8424.
  So the website does not need PulseAudio access, and the two never talk at the same time
  (your `speech_lock` still ignores requests while speaking; the website tells the user
  "La station parle déjà").
- **Default = 10/10 volume and 10/10 speed** (eSpeak `-a 200`, `-s 450`), because Jérôme is used to fast speech.
- **Last change wins:** a website change is used until someone turns a knob; a knob turn is used until
  the website changes it again. The page shows the knob's new value after a refresh.
- Note: at startup the knob position is **not** read anymore — the saved setting is used until a knob moves.

Level → eSpeak values:

| Level | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
|---|---|---|---|---|---|---|---|---|---|---|
| Volume `-a` | 20 | 40 | 60 | 80 | 100 | 120 | 140 | 160 | 180 | 200 |
| Speed `-s` (wpm) | 80 | 121 | 162 | 203 | 244 | 286 | 327 | 368 | 409 | 450 |

## Install

1. Copy the 3 files into `~/bme680/` (back up the old `bme680_test.py` and `knob_feedback.py` first).
2. Restart the button program the same way you start it now.
3. Update the website with Tianshun's latest Sensor branch (`git pull`), restart `webapp.py`.
   If port 8424 is taken, change `CONTROL_PORT` in `station_control.py` and start the website with `--voice-port`.

## Please test on the real station

1. Phone → station Wi‑Fi → `meteo.local` → press **Température**: the station speaker should speak.
2. Press a physical button while it is speaking from the website: it should be ignored, no overlap.
3. **Volume 10/10: does the speaker distort?** **Speed 10/10: still understandable?**
   If not, tell Tianshun the highest good levels — we will make those the default.
4. Turn a knob, then press **Actualiser** on the phone: the value on the page should change.
5. Reboot the Pi: the last volume/speed should be kept.
6. Does max volume drain the battery noticeably?
