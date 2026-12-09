# QR slate: clock sync and episode separation from the video alone

A screen at the station shows two QR codes side by side. Everything the pipeline
needs is read from the recorded videos; there is no log file from the screen or
any capture device.

- Left, **clock QR**: a running clock, a new code every K screen refreshes.
- Right, **separator QR**: the state of the current / last episode, changed from the
  keyboard; shown for `hold` s (default 10) after each Space / Esc / D, blank otherwise.

## Clock

`tau` (ms, float): the `requestAnimationFrame` timestamp of the frame in which a
code was first drawn (DOMHighResTimeStamp, monotonic, ms since page load). A page
load is one slate session `SID` (6 random characters `[0-9A-Z]`); a reload starts
a new SID and a new tau origin. Codes are encoded with tau in units of 0.1 ms.

Code k is on screen from `tau_k` until the next code's `tau_{k+1}` (nominally
`K * refresh period`; recommended 144 Hz screen, K = 7 -> 48.6 ms, the page picks K from the measured refresh). The display latency (draw ->
photons) is the same for every camera filming the screen and cancels in any
camera-to-camera comparison; it is ignored.

## Payloads

QR alphanumeric charset only (`0-9 A-Z space $ % * + - . / :`), fields separated by `/`.

Clock:

    C/<SID>/<STATION>/<T>/<U>
    e.g. C/K3F9QZ/S4/123456789/1765190000123

- `STATION`: `[0-9A-Z]{1,8}`
- `T`: tau in 0.1 ms, non-negative integer (decimal)
- `U`: unix time in ms (integer) when drawn; only for matching day / recording

Separator:

    E/<SID>/<STATION>/<N>/<TASK>/<TS>/<TE>/<STATUS>
    e.g. E/K3F9QZ/S4/12/7/123400000/-/REC

- `N`: episode number in this slate session, integer >= 0 (0 only with IDLE)
- `TASK`: task id, integer >= 0 (0: none)
- `TS`: tau at the start keypress, 0.1 ms integer, or `-`
- `TE`: tau at the end keypress, 0.1 ms integer, or `-`
- `STATUS`: `IDLE` (nothing recorded yet in this slate session: N = 0, TS = TE = `-`),
  `REC` (running: TS set, TE `-`), `DONE` (ended: TS, TE set),
  `DISCARD` (ended and discarded, or cancelled while running: TS, TE set)

## Keys and states (slate page)

    IDLE/DONE/DISCARD --Space--> REC (N+1, TS = now)
    REC --Space--> DONE (TE = now)
    REC --Esc-->   DISCARD (TE = now)               (start pressed by mistake)
    DONE --D-->    DISCARD (same N, TS, TE)         (last episode discarded)
    Left / Right or digits: select TASK (only while not REC; shown on screen)

Keypresses within 0.5 s of the previous accepted one and key auto-repeat are ignored.
The separator QR shows the new state for `hold` s (URL parameter, default 10) after
each accepted Space / Esc / D, then the box goes blank (dark, no code) until the next
one; nothing is shown before the first episode. `hold=0`: always shown (the last
state until the next change). TS / TE are in the payload, so when a camera sees the
code does not matter, only that some camera sees it within those `hold` s: a camera
that sees the END code has episode N completely, one that sees only the START code
has its start (`unseen_end` if no video saw the END). A camera that saw DONE but not
a later D keeps DONE in its own reading; the episode list takes the most final state
seen in any video (DISCARD > DONE > REC).

## Clock line (per video, per SID)

    tau_s = a + b * v'          (seconds; tau_s = tau / 1000)
    v' = v + readout * r        (rolling shutter: frame time = first row read)

- `v`: the frame's presentation time in the video (s, PyAV `frame.time`, the
  same frame times as tag_corners.pkl / episodes.json)
- `r`: the QR center's image row / image height (0 top .. 1 bottom)
- `readout`: sensor readout time (s), GoPro `QuickTime:SensorReadoutTime`
  (`umi.tag_tracking.wrist_sync.head_readout` reads it for a video dict); 0 if unknown

A frame that decodes code k constrains `tau_k <= a + b v' < tau_next`, `tau_next` the
next decoded code's tau of the same SID (or `tau_k + nominal period` if not decoded; the period is estimated from the decoded taus when not given).
Transitions (consecutive frames showing k then k+1) bound the line to within one
camera frame, and since the code period is not a multiple of the camera frame
period, the transitions sample all phases: the fit is sub-frame. Fit: interval
regression (residual = distance of a + b v' to the interval, robust loss) with a
small midpoint term, after a robust initial line through the interval midpoints.
`b` is fitted when the observations span >= 60 s, else fixed to 1.

Inverse: `v' = (tau_s - a) / b` (for episode bounds use v = v', the head frame time).

Head to wrist: `v_wrist' = (a_head + b_head * v_head' - a_wrist) / b_wrist`.

## umi/tag_tracking/slate.py (API)

```python
CLOCK, SEPARATOR = 'clock', 'separator'
STATUSES = ('IDLE', 'REC', 'DONE', 'DISCARD')

def encode_clock(sid: str, station: str, tau_ms: float, unix_ms: int) -> str
def encode_separator(sid: str, station: str, episode: int, task: int,
        tau_start_ms: Optional[float], tau_end_ms: Optional[float], status: str) -> str
def parse_payload(text: str) -> Optional[dict]
    # clock: {'kind': 'clock', 'sid', 'station', 'tau' (ms float), 'unix_ms' (int)}
    # separator: {'kind': 'separator', 'sid', 'station', 'episode', 'task',
    #             'tau_start' (ms float or None), 'tau_end' (ms float or None), 'status'}
    # None if not a valid slate payload (wrong prefix / fields / values)

def fit_clock_line(frames: np.ndarray, times: np.ndarray, taus_ms: np.ndarray, rows: np.ndarray,
        readout: float, nominal_period_ms: Optional[float] = None, min_span_for_rate: float = 60.0) -> Optional[dict]
    # one video, one SID: frame indices, frame times v (s), decoded tau (ms), QR row (0..1)
    # -> {'a', 'b', 'residual_ms', 'n', 'n_inliers', 'n_transitions', 'first', 'last',
    #     'rate_fitted': bool}   (first / last: v of the first / last observation, s)
    # None if fewer than 3 decoded frames

def video_time(line: dict, tau_ms: float) -> float          # inverse, s
def slate_time(line: dict, v: float) -> float               # forward, tau ms

def episodes_from_separators(readings: Sequence[dict]) -> Tuple[List[dict], List[dict]]
    # readings: parsed separators (any videos / frames, duplicates fine)
    # -> episodes [{'sid', 'station', 'episode', 'task', 'tau_start', 'tau_end', 'status'}]
    #    sorted by (sid order of first tau_start, episode), one per (sid, episode), status
    #    DONE or DISCARD (most final state seen wins: DISCARD > DONE > REC);
    #    problems [{'sid', 'episode', 'problem': 'unseen_end' | 'missing' | 'conflict', ...}]
    #    unseen_end: only REC seen; missing: a gap in the episode numbers;
    #    conflict: same (sid, episode) with different task / tau_start / tau_end
```

## tag_tracking/slate.json (00q_decode_slate.py)

```
{
  "parameters": {...},
  "videos": {
    "<demo dir name>": {
      "camera_serial", "fps", "n_frames", "height", "readout",
      "scan": {"n_scanned", "n_clock", "n_separator"},
      "clock": {"<SID>": {"station", "frames": [...], "times": [...], "taus": [...], "rows": [...],
                          "line": {fit_clock_line output} or null}},
      "separators": [{"text", "first_frame", "last_frame", "first_time", "last_time", "n_frames",
                      ...parse_payload fields}]          # one entry per distinct payload
    }
  }
}
```

## Segmentation (episodes.boundary: slate)

`00b_segment_episodes.py` with `episodes: {boundary: slate}` builds `episodes.json`
from `slate.json` only: separators seen in any video of the session (head or wrist)
give the episodes (`episodes_from_separators`); each episode is placed in the head
video whose clock line (same SID) covers it, `task_start / task_end = video_time(...)`
of tau_start / tau_end, `start / end` = those -/+ `slate_pad_sec` (default 1.0, clipped
to the video), `active_start / active_end` = task_start / task_end. Extra keys:
`episode_id`, `task_id`, `slate_sid`, `slate_residual_ms`. `n_bangs` 0,
`audio_clock` {}. DISCARD -> `rejected` with status `discard`; problems -> `rejected`
(`unseen_end`, `no_slate_line`: no head clock line of that SID covers it within
`slate_max_extrapolate_sec`, default 120, `spans_videos`). `03t_trim_docking` is
skipped by the pipeline in slate mode (the task interval is already set).

## Sync without audio (sync_offsets.json, 00q_decode_slate.py)

In slate mode the slate clock replaces the audio sync (`06a_estimate_audio_sync.py` is not run).
Each clock code carries `U` (unix ms when drawn) besides tau: per video and SID the slate epoch is
`epoch_ms = median(U - tau)` (stored in `slate.json` per SID with `epoch_spread_ms`, the MAD); the
session epoch of a SID is the median over the videos, so every video of one SID uses the same
epoch and its error cancels between them (only videos synced to different SIDs, after a page
reload, carry the epoch error, ~1 ms). A video's start (unix s of video time v' = 0) from its best
line (most inliers, then lowest residual): `(epoch_SID + 1000 a) / 1000`; lines of different SIDs
of one video disagreeing by more than 5 ms are reported.

`<session>/sync_offsets.json` (schema of `audio_sync_offsets.json`):

```
{
  "source": "slate",
  "clock_shift_sec": median over videos with a line of (slate start - timecode start),
  "chapter_gap_sec": 2.0,
  "epochs": {"<SID>": {"epoch_ms", "spread_ms", "n_videos"}},
  "videos": {"<demo dir name>": {"camera_serial", "offset_sec": float or null, "slate_start_unix",
             "sid", "residual_ms", "rate" (line b), "source": "line" | "chapter" | null,
             "chapter_of", "sid_disagreement_ms"}},
  "never_saw_clock": [...], "disagreements": [{"name", "starts_ms": {"<SID>": ms vs the best line}}]
}
```

`offset_sec = slate_start_unix - clock_shift_sec - timecode start`; `get_session_videos` uses
`start_timestamp = timecode start + offset_sec` (the shift is common to all videos and keeps the
offsets near 0 as with audio sync). It reads `sync_offsets.json` whenever it exists, else
`audio_sync_offsets.json`; `00b_segment_episodes.py` fails if `sync_offsets.json` exists and
`episodes.boundary` is not `slate`.

- Every camera must see the clock QR at least once per recording. A video without a clock line
  gets `offset_sec` null and its whole recording is left out (`never saw the clock` in the log).
- GoPro chapters (one recording split into files, frame-contiguous on the same camera clock): a
  file without a line inherits from the previous file of the same `camera_serial` whose timecode
  end is within `--chapter_gap_sec` (default 2 s) of its timecode start (`start = previous start +
  previous n_frames / fps`), or from the next such file (`start = next start - n_frames / fps`),
  recursively (`"source": "chapter"`, `"chapter_of"`).

## Implementation notes and known limits (from the first implementation)

- Decoder: `cv2.QRCodeDetectorAruco` (OpenCV >= 4.8); the classic `cv2.QRCodeDetector`
  missed ~40 % of the codes on synthetic video. `zxingcpp` is used if installed.
- Phase sweep: the clock codes change only at screen refreshes; each code shifts the
  phase of the change within a camera frame by `K / refresh mod 1 / fps`, and a line is
  sub-ms only once the changes have hit every part of the camera frame. Against 59.94 fps
  cameras a 60 Hz screen (K = 3) sweeps the frame only every ~16 s: sub-ms needs ~15 s of
  the clock QR in view per camera, short glances (2-3 s, wrist cameras) are off by up to
  ~7 ms; 120 / 240 Hz are near multiples of 59.94 and slow too, and a 59.94 Hz screen never
  sweeps. Recommended: a 144 Hz screen with K = 7 (20.6 codes/s, 2.91 camera frames per
  code, ~1 s to cover the frame; synthetic 2-3 s glances fit a to < ~1 ms), or 165 Hz
  K = 7; 75 Hz K = 4 (~2.6 s) as a budget option. The page measures its refresh rate at
  startup and, without `k` in the URL, chooses K once per page load (the first 1.5 s use
  K = 3): among the K whose code period is 2.0-3.6 frames of the camera rate given by the
  page's `fps` parameter (default 60000/1001), the one whose code-change phases cover
  every 1 ms of the camera frame fastest (`SlateLogic.chooseK`; ties within 0.3 s: the
  period closest to 3 frames). It shows the measured Hz, K and codes/s, and a warning
  when covering takes > 5 s (`60 Hz screen: sync needs ~15 s of clock in view per camera;
  use a 144 Hz screen`). An explicit `k` overrides the choice. The payload does not carry
  K: `fit_clock_line` estimates the code period from the decoded taus
  (`estimate_period_ms`; `nominal_period_ms` None, the 00q default). Monitor advice:
  `tools/slate/README.md`.
- Exposure: a frame decodes the code shown for most of its exposure, so a line refers
  to mid-exposure (a offset by ~exposure / 2). Head-to-wrist mappings with different
  exposures carry (e_head - e_wrist) / 2.
- episodes_from_separators orders SIDs by first appearance in the readings (taus of
  different SIDs are not comparable); `missing` covers gaps between the lowest and
  highest episode number seen per SID; `conflict` episodes are left out of the episodes
  and reported as problems (00b lists them as unplaced). IDLE readings are ignored.
- Slate page: task keys select the task of the next episode (fixed into TASK at the
  start keypress, never changed afterwards); the 0.5 s debounce applies to Space, Esc, D.
- 00b in slate mode reads the video starts from sync_offsets.json (see "Sync without audio").
- Logs: decode_slate writes logs/05q_decode_slate.log; the other steps keep their log numbers.
