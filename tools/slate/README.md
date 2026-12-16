# QR slate (station screen)

`slate.html` shows two QR codes side by side on a screen at the station:

- left, **clock QR**: `C/<SID>/<STATION>/<T>/<U>`, a new code every `K` screen refreshes
  (K chosen automatically from the measured refresh rate, see [Screen](#screen));
- right, **separator QR**: `E/<SID>/<STATION>/<N>/<TASK>/<TS>/<TE>/<STATUS>`, the state of
  the current / last episode, changed from the keyboard.

The cameras film it and the pipeline decodes both from the videos. The page logs and
saves nothing: what the cameras see is the only record. Payloads, the clock definition
and the key / state machine are specified in `docs/qr_slate_spec.md`.

## Open it

**One file: `QR_slate.html`.** Copy it to the station computer (USB stick, chat, email) and
double-click it. It opens in the browser (Chrome recommended; Firefox works), offline, with no
install and no server:

1. type the station (e.g. `S1`) and the tasks, one per line, in order (optional; the last
   values are remembered);
2. click **Start**: the page goes full screen and shows the two QR codes.

To change station or tasks, reload the page (F5). Reloading starts a new slate session (new
SID, new clock origin): fine between recordings, not during one (while REC the browser asks).

On the station computer, once:

- disable screen sleep / screensaver / auto-lock (the page also asks for a screen wake lock
  where the browser supports it, but do not rely on it);
- brightness: high enough that the white is clearly white in the camera image, not so high
  that the QR blooms; turn off auto-brightness / night light / "true tone";
- close other heavy programs: a warning appears top left when frames are dropped
  (a refresh interval > 1.5x the median); one at load or after switching windows is harmless.

`QR_slate.html` is generated from `slate.html`, `slate_logic.js` and `qrcode.js`
(`python tools/slate/build_standalone.py` after changing them; `tests/test_slate_standalone.py`
fails while it is out of date). `slate.html` itself works the same with the two `.js` files
next to it. Settings can also be given in the URL, which starts the slate at once without the
setup screen (`slate.html?station=S4&tasks=pour%20water,fold%20towel`, see below).

## Foot pedal

A VEC Infinity USB foot pedal (PI Engineering, USB 05f3:00ff, three pedals) runs the slate
hands-free, no keyboard needed:

| pedal | tap | hold 1 s |
|---|---|---|
| middle | start / end the episode | - |
| left | previous task (not while REC) | cancel the running episode, or discard the last one |
| right | next task (not while REC) | same as left |

A tap never discards; the pedals step over task 0 (no task). The middle pedal acts on the
press, so the episode's start / end are the press time. Chrome or Edge (WebHID); Firefox and
Safari have no WebHID.

- On the setup screen click **Connect foot pedal** and pick the pedal in Chrome's list (once
  per computer). Later the page reconnects by itself, also when the pedal is replugged; while
  the slate runs, **P** connects it. The info line shows `foot pedal on`.
- The same 0.5 s rule as the keys applies to start / end / cancel / discard, and the pedals beep
  like the keys.

Windows and macOS: nothing to set up. **Linux: allow the pedal once** (the browser may not
open it otherwise: `cannot be opened (NotAllowedError)` / `SecurityError` on the setup screen):

    echo 'KERNEL=="hidraw*", ATTRS{idVendor}=="05f3", ATTRS{idProduct}=="00ff", MODE="0660", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/60-vec-footpedal.rules
    sudo udevadm control --reload-rules && sudo udevadm trigger

then unplug and replug the pedal.

## URL parameters

| parameter | default | meaning |
|-----------|---------|---------|
| `station` | `S1` | station id, `[0-9A-Z]{1,8}` (lowercase is uppercased). Invalid -> the page shows an error instead of QRs. |
| `k` | auto | screen refreshes per clock code. Default: chosen from the measured refresh rate and `fps` (see [Screen](#screen)); an explicit `k` overrides it (a warning still shows when it is a poor choice). |
| `fps` | `60000/1001` | camera frame rate the automatic K is chosen for: a number or a fraction `a/b` (GoPro "60 fps" = 59.94) |
| `tasks` | none | comma-separated task names; task ids are 1..n in that order (0 = none). A single number `n` gives n unnamed tasks. Without it the task is always 0. |
| `module` | fit | QR module size in CSS px (default: as large as fits the screen) |
| `hold` | `10` | seconds the separator QR is shown after each Space / Esc / D; blank otherwise (and before the first episode). `0` = always shown. |

## Keys

| key | when | effect |
|-----|------|--------|
| Space | IDLE / DONE / DISCARD | start episode N+1 (REC), TS = now, task = the selected task |
| Space | REC | end the episode (DONE), TE = now |
| Esc | REC | cancel the running episode (DISCARD), TE = now |
| D | DONE | discard the last episode (DISCARD, same N / TS / TE) |
| Left / Right, 0-9 | not REC | select the task for the next episode (digits: tasks 0-9 directly; more than 9 tasks: arrows) |
| F | any | toggle full screen |

Every accepted key beeps (higher tone for start, lower for discard). Space / Esc / D
within 0.5 s of the previous accepted Space / Esc / D, and key auto-repeat, are ignored
(a small "ignored: ..." note appears top right). Frame colour and banner show the state:
gray IDLE, green REC, blue DONE, red DISCARD, with episode number, task and the elapsed /
episode time.

## Screen

The clock code changes only at screen refreshes. A camera frame decodes the code shown
for most of its exposure, so a single frame only says "the change happened within this
frame"; the clock line gets sub-ms only once the code changes have fallen on every part
of the camera frame (the fit then interpolates between them). Each code shifts the
change's phase within the camera frame by `K / refresh mod 1 / fps`. On a 60 Hz screen
against 59.94 fps cameras that is 0.05 ms per code, so a full sweep of the 16.7 ms frame
takes ~16 s, and a camera that glances at the clock for 2-3 s is off by up to ~7 ms; on a
59.94 Hz screen the phase never moves.

The page measures the refresh rate at startup (rAF timestamps over 1.5 s, then every
second) and, without `k` in the URL, picks K once per page load: among the K whose code
period is 2.0-3.6 camera frames (`fps`), the one whose code-change phases cover every 1 ms
of the camera frame fastest (within 0.3 s of the fastest: the period closest to 3 camera
frames). The first 1.5 s use K = 3. The bottom info line shows
`clock K=7 (auto), 20.6 codes/s @ 144 Hz`; a warning appears bottom left when the time to
cover the camera frame is > 5 s (e.g. `60 Hz screen: sync needs ~15 s of clock in view per
camera; use a 144 Hz screen`), when an explicit `k` gives < 2 camera frames per code, or
when the refresh rate later differs by > 5 % from the one K was chosen for (reload).
The payload does not carry K; the decoder estimates the code period from the decoded taus.

Automatic K against 59.94 fps cameras (`time to sub-ms`: clock in view until the code
changes have hit every 1 ms of the camera frame; synthetic 2-3 s glances at 144 Hz / K 7
give a to < ~1 ms, at 60 Hz / K 3 up to ~7 ms):

| screen refresh (Hz) | K | codes/s | code period (ms) | camera frames / code | time to sub-ms |
|---|---|---|---|---|---|
| **144** | **7** | 20.6 | 48.6 | 2.91 | ~1.1 s |
| **165** | **7** | 23.6 | 42.4 | 2.54 | ~0.9 s |
| 75 (budget) | 4 | 18.8 | 53.3 | 3.20 | ~2.6 s |
| 100 | 6 | 16.7 | 60.0 | 3.60 | ~2.6 s |
| 240 | 13 | 18.5 | 54.2 | 3.25 | ~2.8 s |
| 90 | 5 | 18.0 | 55.6 | 3.33 | ~4.3 s |
| 120 (avoid) | 7 | 17.1 | 58.3 | 3.50 | ~6.8 s |
| 60 (avoid) | 3 | 20.0 | 50.0 | 3.00 | ~15 s |
| 59.94 (avoid) | 3 | 20.0 | 50.1 | 3.00 | never |

(Other K on the same screen can be much worse: 144 Hz K 6 ~7 s, 100 Hz K 5 ~15 s. 120 /
240 Hz are near multiples of 59.94 and sweep slowly with every K.) The times are for the
nominal rate; the measured rate (e.g. 143.98 Hz) is what the page uses.

Recommended: a **144 Hz** monitor (165 Hz is as good; 75 Hz is a budget option).

- Set the OS display mode to 144 Hz explicitly (monitors often come up at 60 Hz); check
  the Hz shown on the page.
- Disable variable refresh rate (G-Sync / FreeSync / Adaptive Sync / VRR) in the OS, the
  GPU driver and the monitor menu: the clock assumes a fixed refresh.
- Avoid PWM backlight flicker (dark bands across the QR in the camera image): a monitor
  with DC dimming / flicker-free or a high PWM frequency, or brightness at 100 %.
- Matte (anti-glare) screen.
- The page measures what the browser actually delivers: run it full screen on that
  monitor (with several monitors, the one it is shown on).

## Placement

- Both QRs must be in view of the **head camera** at the moments that matter; wrist
  cameras seeing it as well helps (each video gets its own clock line).
- Put the screen where it can be filmed fairly square-on and large: each module should be
  at least ~3 px in the camera image (more for motion blur); avoid glare on the screen.
- Look at the screen (with the head camera) within `hold` s (default 10) of each keypress:
  after START and after END (and after D). The separator QR is shown only for those `hold`
  s, then goes blank; a boundary whose code no camera saw is lost (an END no camera saw:
  the episode is rejected as `unseen_end`). Its TS / TE are in the code, so the exact
  moment it is seen does not matter. With `hold=0` it is always shown, and any glance
  between the END of episode N and the START of N+1 recovers episode N completely.
- Point the cameras at the clock QR now and then for a few seconds during long sessions,
  so each video has clock readings (fit of the clock rate needs >= 60 s of span).

## Files

- `QR_slate.html`: the one-file slate to copy to station computers (generated, see above)
- `build_standalone.py`: writes `QR_slate.html`
- `slate.html`: the page (canvas rendering, rAF clock loop, layout, keys, beep)
- `slate_logic.js`: payload encoding, SID, URL parameters, key / state machine, refresh
  rate estimate and automatic K (browser + Node)
- `qrcode.js`: vendored QR encoder, qrcode-generator 2.0.4 by Kazuhiko Arase (MIT)
- `test_slate_logic.js`: `node tools/slate/test_slate_logic.js`
