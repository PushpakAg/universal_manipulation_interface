// Slate page logic (pure, no DOM): payload encoding, SID generation, URL
// parameters and the key / state machine. Contract: docs/qr_slate_spec.md.
// Loaded by slate.html as a plain <script> (global SlateLogic) and by Node
// (require('./slate_logic.js')) for tests.
(function (root) {
  'use strict';

  var STATUSES = ['IDLE', 'REC', 'DONE', 'DISCARD'];
  var SID_CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  var SID_LEN = 6;
  var STATION_RE = /^[0-9A-Z]{1,8}$/;
  var SID_RE = /^[0-9A-Z]{6}$/;
  var ALNUM_RE = /^[0-9A-Z $%*+\-.\/:]*$/;   // QR alphanumeric charset
  var CLOCK_RE = /^C\/([0-9A-Z]{6})\/([0-9A-Z]{1,8})\/(\d+)\/(\d+)$/;
  var SEPARATOR_RE = /^E\/([0-9A-Z]{6})\/([0-9A-Z]{1,8})\/(\d+)\/(\d+)\/(\d+|-)\/(\d+|-)\/(IDLE|REC|DONE|DISCARD)$/;
  var DEBOUNCE_MS = 500;
  var CAMERA_FPS = 60000 / 1001;   // GoPro "60 fps"

  // tau (ms, float) -> integer in units of 0.1 ms (rounded)
  function tauUnits(tauMs) {
    if (typeof tauMs !== 'number' || !isFinite(tauMs) || tauMs < 0) {
      throw new Error('tau must be a finite number >= 0, got ' + tauMs);
    }
    return Math.round(tauMs * 10);
  }

  function checkSid(sid) {
    if (!SID_RE.test(sid)) throw new Error('bad SID ' + sid);
  }

  function checkStation(station) {
    if (!STATION_RE.test(station)) throw new Error('bad station ' + station);
  }

  function checkInt(name, v) {
    if (typeof v !== 'number' || !isFinite(v) || v < 0 || Math.floor(v) !== v) {
      throw new Error(name + ' must be an integer >= 0, got ' + v);
    }
  }

  // C/<SID>/<STATION>/<T>/<U>
  function encodeClock(sid, station, tauMs, unixMs) {
    checkSid(sid);
    checkStation(station);
    var u = Math.round(unixMs);
    checkInt('unix_ms', u);
    return ['C', sid, station, String(tauUnits(tauMs)), String(u)].join('/');
  }

  // E/<SID>/<STATION>/<N>/<TASK>/<TS>/<TE>/<STATUS>
  function encodeSeparator(sid, station, episode, task, tsMs, teMs, status) {
    checkSid(sid);
    checkStation(station);
    checkInt('episode', episode);
    checkInt('task', task);
    if (STATUSES.indexOf(status) < 0) throw new Error('bad status ' + status);
    var ts = tsMs === null || tsMs === undefined ? null : tauUnits(tsMs);
    var te = teMs === null || teMs === undefined ? null : tauUnits(teMs);
    var ok;
    if (status === 'IDLE') ok = episode === 0 && ts === null && te === null;
    else if (status === 'REC') ok = episode >= 1 && ts !== null && te === null;
    else ok = episode >= 1 && ts !== null && te !== null;
    if (!ok) throw new Error('inconsistent separator fields for ' + status);
    return ['E', sid, station, String(episode), String(task),
      ts === null ? '-' : String(ts), te === null ? '-' : String(te), status].join('/');
  }

  // Inverse of the encoders (used by tests; mirrors umi/tag_tracking/slate.py parse_payload).
  function parsePayload(text) {
    var m = CLOCK_RE.exec(text);
    if (m) {
      return { kind: 'clock', sid: m[1], station: m[2], tau: parseInt(m[3], 10) / 10,
        unix_ms: parseInt(m[4], 10) };
    }
    m = SEPARATOR_RE.exec(text);
    if (m) {
      return { kind: 'separator', sid: m[1], station: m[2], episode: parseInt(m[3], 10),
        task: parseInt(m[4], 10),
        tau_start: m[5] === '-' ? null : parseInt(m[5], 10) / 10,
        tau_end: m[6] === '-' ? null : parseInt(m[6], 10) / 10, status: m[7] };
    }
    return null;
  }

  // rand(): uniform in [0, 1). Default: crypto.getRandomValues when available.
  function defaultRand() {
    var c = (typeof globalThis !== 'undefined' && globalThis.crypto) || null;
    if (c && c.getRandomValues) {
      var a = new Uint32Array(1);
      c.getRandomValues(a);
      return a[0] / 4294967296;
    }
    return Math.random();
  }

  function makeSid(rand) {
    rand = rand || defaultRand;
    var s = '';
    for (var i = 0; i < SID_LEN; i++) {
      s += SID_CHARS.charAt(Math.min(SID_CHARS.length - 1, Math.floor(rand() * SID_CHARS.length)));
    }
    return s;
  }

  // URL parameters -> {station, k, tasks: [names] (task id i+1), module, errors: []}
  //   station: [0-9A-Z]{1,8} (uppercased), default S1
  //   k: screen refreshes per clock code, integer 1..60; default null = chosen
  //      automatically from the measured refresh rate (chooseK)
  //   fps: camera frame rate (Hz) for the automatic K, a number or a fraction
  //        a/b (e.g. 60000/1001), default 60000/1001 (GoPro "60 fps")
  //   tasks: comma-separated names (ids 1..n), or a single integer n (n unnamed tasks)
  //   module: QR module size in CSS px (optional; default: fit the screen)
  function parseParams(search) {
    var p = {};
    String(search || '').replace(/^\?/, '').split('&').forEach(function (kv) {
      if (!kv) return;
      var i = kv.indexOf('=');
      var k = decodeURIComponent((i < 0 ? kv : kv.slice(0, i)).replace(/\+/g, ' '));
      var v = i < 0 ? '' : decodeURIComponent(kv.slice(i + 1).replace(/\+/g, ' '));
      p[k.toLowerCase()] = v;
    });
    var out = { station: 'S1', k: null, fps: CAMERA_FPS, tasks: [], module: null,
      hold: SEPARATOR_HOLD_SEC, errors: [] };
    if (p.station !== undefined) {
      var st = p.station.trim().toUpperCase();
      if (STATION_RE.test(st)) out.station = st;
      else out.errors.push('station must be 1-8 characters 0-9 A-Z, got "' + p.station + '"');
    }
    if (p.k !== undefined) {
      var k = Number(p.k);
      if (Math.floor(k) === k && k >= 1 && k <= 60) out.k = k;
      else out.errors.push('k must be an integer 1..60, got "' + p.k + '"');
    }
    if (p.fps !== undefined && p.fps !== '') {
      var fm = /^\s*([0-9]*\.?[0-9]+)\s*(?:\/\s*([0-9]*\.?[0-9]+)\s*)?$/.exec(p.fps);
      var fps = fm ? Number(fm[1]) / (fm[2] === undefined ? 1 : Number(fm[2])) : NaN;
      if (isFinite(fps) && fps >= 1 && fps <= 1000) out.fps = fps;
      else out.errors.push('fps must be a number or a fraction a/b in 1..1000, got "' + p.fps + '"');
    }
    if (p.tasks !== undefined && p.tasks.trim() !== '') {
      var t = p.tasks.trim();
      if (/^\d+$/.test(t)) {
        for (var j = 1; j <= parseInt(t, 10); j++) out.tasks.push('');
      } else {
        out.tasks = t.split(',').map(function (s) { return s.trim(); });
      }
    }
    if (p.module !== undefined && p.module !== '') {
      var m = Number(p.module);
      if (m > 0 && isFinite(m)) out.module = m;
      else out.errors.push('module must be a positive number, got "' + p.module + '"');
    }
    if (p.hold !== undefined && p.hold !== '') {
      var h = Number(p.hold);
      if (isFinite(h) && h >= 0) out.hold = h;
      else out.errors.push('hold must be a number of seconds >= 0 (0 = always shown), got "' + p.hold + '"');
    }
    return out;
  }

  // The separator QR is shown for holdSec seconds after each accepted Space / Esc / D
  // (state.lastAccept) and blank otherwise; holdSec 0 = always shown. Hidden before
  // the first episode. now: ms, same clock as lastAccept.
  var SEPARATOR_HOLD_SEC = 10;
  function separatorVisible(state, now, holdSec) {
    if (!holdSec) return true;
    return now - state.lastAccept < holdSec * 1000;
  }

  // ---------------------------------------------------------------------------
  // State machine
  //
  //   IDLE/DONE/DISCARD --Space--> REC (N+1, TS = now, TASK = selected task)
  //   REC --Space--> DONE (TE = now)
  //   REC --Esc-->   DISCARD (TE = now)
  //   DONE --D-->    DISCARD (same N, TS, TE)
  //   Left / Right / digits: select the task for the next episode (not while REC)
  //
  // state: {status, episode, task, ts, te, selected, nTasks, lastAccept}
  //   task: TASK of the shown episode (fixed at its start; 0 in IDLE)
  //   selected: task id chosen for the next episode (shown on screen, not in the QR:
  //             changing it must not change the TASK of an episode already shown)
  //   ts / te: tau ms (float) or null; lastAccept: time of the last accepted
  //            Space / Esc / D (ms, same clock as ts / te)

  function createState(nTasks) {
    return { status: 'IDLE', episode: 0, task: 0, ts: null, te: null,
      selected: nTasks > 0 ? 1 : 0, nTasks: nTasks || 0, lastAccept: -Infinity };
  }

  function copy(s, changes) {
    var o = {};
    for (var k in s) o[k] = s[k];
    for (var c in changes) o[c] = changes[c];
    return o;
  }

  // Normalize a KeyboardEvent-like {key, code} into an action name or null.
  function keyAction(ev) {
    var key = ev.key, code = ev.code;
    if (code === 'Space' || key === ' ' || key === 'Spacebar') return 'space';
    if (key === 'Escape' || key === 'Esc' || code === 'Escape') return 'esc';
    if (key === 'd' || key === 'D' || code === 'KeyD') return 'discard';
    if (key === 'ArrowLeft' || key === 'Left') return 'left';
    if (key === 'ArrowRight' || key === 'Right') return 'right';
    if (typeof key === 'string' && /^[0-9]$/.test(key)) return 'digit' + key;
    return null;
  }

  // handleKey(state, ev, t) -> {state, accepted, action, reason}
  //   ev: {key, code, repeat}; t: time of the key event (ms, same clock as rAF).
  //   accepted: the key changed something (beep); state is unchanged otherwise.
  //   Debounce: Space / Esc / D within DEBOUNCE_MS of the previous accepted
  //   Space / Esc / D are ignored. Task selection keys are not debounced and do
  //   not arm the debounce (so "pick task, then Space" right away works).
  function handleKey(state, ev, t) {
    var action = keyAction(ev);
    var no = function (reason) { return { state: state, accepted: false, action: action, reason: reason }; };
    var yes = function (s) { return { state: s, accepted: true, action: action, reason: null }; };
    if (action === null) return no('not a slate key');
    if (ev.repeat) return no('auto-repeat');
    var st = state.status;

    if (action === 'space' || action === 'esc' || action === 'discard') {
      if (t - state.lastAccept < DEBOUNCE_MS) return no('debounce');
      if (action === 'space') {
        if (st === 'REC') return yes(copy(state, { status: 'DONE', te: t, lastAccept: t }));
        return yes(copy(state, { status: 'REC', episode: state.episode + 1, task: state.selected,
          ts: t, te: null, lastAccept: t }));
      }
      if (action === 'esc') {
        if (st !== 'REC') return no('Esc only while REC');
        return yes(copy(state, { status: 'DISCARD', te: t, lastAccept: t }));
      }
      if (st !== 'DONE') return no('D only after DONE');
      return yes(copy(state, { status: 'DISCARD', lastAccept: t }));
    }

    // task selection
    if (st === 'REC') return no('task selection not while REC');
    var n = state.nTasks;
    if (n <= 0) return no('no tasks configured');
    var sel;
    if (action === 'left') sel = (state.selected - 1 + n + 1) % (n + 1);
    else if (action === 'right') sel = (state.selected + 1) % (n + 1);
    else {
      sel = parseInt(action.slice(5), 10);
      if (sel > n) return no('no task ' + sel);
    }
    // foot pedal (no keyboard): steps over 0 (no task), tasks 1..n only
    if (ev.pedal && sel === 0) sel = action === 'left' ? n : 1;
    if (sel === state.selected) return no('task already selected');
    return yes(copy(state, { selected: sel }));
  }

  function separatorPayload(sid, station, state) {
    return encodeSeparator(sid, station, state.episode, state.task, state.ts, state.te, state.status);
  }

  // Median of an array of numbers (copy sorted); NaN if empty.
  function median(xs) {
    if (!xs.length) return NaN;
    var a = xs.slice().sort(function (x, y) { return x - y; });
    var h = a.length >> 1;
    return a.length % 2 ? a[h] : (a[h - 1] + a[h]) / 2;
  }

  // ---------------------------------------------------------------------------
  // Refresh rate and automatic K
  //
  // The clock code changes only at screen refreshes, every K refreshes. Seen by a
  // camera at fps, the time of a code change within a camera frame (its phase)
  // advances by (K / refresh) mod (1 / fps) per code; the clock line fit is
  // sub-ms only once the changes have hit every part of the camera frame. On a
  // 60 Hz screen against 59.94 fps this takes ~16 s, on 144 Hz with K = 7 ~1 s.

  // Refresh rate (Hz) from rAF timestamps (ms, increasing): the median interval
  // gives the frame count of every interval (dropped frames count as several),
  // the total time / total frame count the rate (finer than the 0.1 ms
  // timestamp quantization: tells 59.94 from 60). NaN with < 10 intervals.
  function estimateRefreshHz(timestamps) {
    var n = timestamps.length;
    if (n < 11) return NaN;
    var dts = [];
    for (var i = 1; i < n; i++) dts.push(timestamps[i] - timestamps[i - 1]);
    var med = median(dts);
    if (!(med > 0)) return NaN;
    var frames = 0;
    dts.forEach(function (dt) { frames += Math.max(1, Math.round(dt / med)); });
    return 1000 * frames / (timestamps[n - 1] - timestamps[0]);
  }

  // Time (s) until the code-change phases within a camera frame have hit every
  // binMs bin of the frame (code changes at n * K / refresh, n = 0, 1, ...);
  // Infinity if not within maxSec (e.g. a 59.94 Hz screen against 59.94 fps).
  function coverageTime(refreshHz, k, cameraFps, binMs, maxSec) {
    binMs = binMs || 1;
    maxSec = maxSec || 60;
    var period = k / refreshHz, frameMs = 1000 / cameraFps;
    var nBins = Math.ceil(frameMs / binMs - 1e-9), left = nBins, hit = new Uint8Array(nBins);
    var nMax = Math.floor(maxSec / period);
    for (var n = 0; n <= nMax; n++) {
      var t = n * period * 1000;
      var phase = t - Math.floor(t / frameMs) * frameMs;
      var bin = Math.min(nBins - 1, Math.max(0, Math.floor(phase / binMs)));
      if (!hit[bin]) {
        hit[bin] = 1;
        if (--left === 0) return n * period;
      }
    }
    return Infinity;
  }

  var K_MIN_FRAMES = 2.0, K_MAX_FRAMES = 3.6;   // code period range, camera frames
  var K_TIE_SEC = 0.3;        // coverage times within this of the best count as equal
  var POOR_COVERAGE_SEC = 5;  // above this the refresh rate is poor for sync

  // Clock K for a screen at refreshHz filmed at cameraFps: among the K whose
  // code period is K_MIN_FRAMES..K_MAX_FRAMES camera frames, the one whose
  // code-change phases cover the camera frame fastest (coverageTime, 1 ms bins);
  // within K_TIE_SEC of the fastest, the period closest to 3 camera frames
  // (codes held longer decode more reliably). No K in range: the period closest
  // to 50 ms. Returns {k, refreshHz, cameraFps, codesPerSec, framesPerCode,
  // coverageSec, poor, candidates: [{k, framesPerCode, coverageSec}]}.
  function chooseK(refreshHz, cameraFps) {
    cameraFps = cameraFps || CAMERA_FPS;
    var candidates = [];
    for (var k = 1; k <= 60; k++) {
      var frames = k / refreshHz * cameraFps;
      if (frames >= K_MIN_FRAMES && frames <= K_MAX_FRAMES) {
        candidates.push({ k: k, framesPerCode: frames, coverageSec: coverageTime(refreshHz, k, cameraFps) });
      }
    }
    var best;
    if (candidates.length) {
      var fastest = Math.min.apply(null, candidates.map(function (c) { return c.coverageSec; }));
      candidates.forEach(function (c) {
        var tie = isFinite(fastest) ? c.coverageSec <= fastest + K_TIE_SEC : true;
        if (tie && (!best || Math.abs(c.framesPerCode - 3) < Math.abs(best.framesPerCode - 3))) best = c;
      });
      best = best.k;
    } else {
      best = Math.min(60, Math.max(1, Math.round(refreshHz * 0.05)));
    }
    return describeK(refreshHz, best, cameraFps, candidates);
  }

  // Figures of a given K (explicit ?k=) in the chooseK format.
  function describeK(refreshHz, k, cameraFps, candidates) {
    cameraFps = cameraFps || CAMERA_FPS;
    var cov = coverageTime(refreshHz, k, cameraFps), frames = k / refreshHz * cameraFps;
    // poor: slow phase sweep, or codes shown for < K_MIN_FRAMES camera frames (blurred / skipped codes)
    return { k: k, refreshHz: refreshHz, cameraFps: cameraFps, codesPerSec: refreshHz / k,
      framesPerCode: frames, coverageSec: cov, poor: !(cov <= POOR_COVERAGE_SEC) || frames < K_MIN_FRAMES,
      candidates: candidates || [] };
  }

  // On-screen warning for a poor refresh rate / K, or '' if fine.
  function syncWarning(info) {
    if (!info.poor) return '';
    var hz = info.refreshHz.toFixed(Math.abs(info.refreshHz - Math.round(info.refreshHz)) < 0.03 ? 0 : 2);
    var fr = info.framesPerCode;
    var what = fr < K_MIN_FRAMES
      ? 'K=' + info.k + ' gives ' + fr.toFixed(2) + ' camera frames per code (use 2-3.6)' : '';
    // the screen is fine with another K (explicit ?k=): say so instead of blaming the screen
    var auto = chooseK(info.refreshHz, info.cameraFps);
    var advice = auto.poor || auto.k === info.k ? 'use a 144 Hz screen' : 'omit k for automatic K=' + auto.k;
    if (what && info.coverageSec <= POOR_COVERAGE_SEC) return hz + ' Hz screen, ' + what + '; ' + advice;
    if (what) what += '; ';
    var kTxt = what || auto.k === info.k ? '' : ' K=' + info.k;
    if (!isFinite(info.coverageSec)) {
      return hz + ' Hz screen,' + (kTxt || ' K=' + info.k) + ': ' + what +
        'the clock phase never sweeps the camera frame (no sub-frame sync); ' + advice;
    }
    return hz + ' Hz screen' + kTxt + (what ? ', ' + what : ': ') + 'sync needs ~' +
      Math.round(info.coverageSec) + ' s of clock in view per camera; ' + advice;
  }

  // ---- foot pedal (WebHID) ------------------------------------------------------
  // VEC Infinity USB foot pedal (PI Engineering, 05f3:00ff): three pedals, each input
  // report a bitmask of the pedals held down (left 1, middle 2, right 4) in its first
  // byte(s). Hands-free, no keyboard:
  //   middle down                      Space: start / end the episode (on the press, so
  //                                    TS / TE are the press time)
  //   left / right tapped (< hold)     previous / next task (ArrowLeft / ArrowRight; not while REC)
  //   left or right held PEDAL_HOLD_MS cancel the running episode (Esc) while REC, else
  //                                    discard the last episode (D); a tap never discards
  var PEDAL_FILTERS = [{ vendorId: 0x05f3, productId: 0x00ff }];
  var PEDAL_LEFT = 1, PEDAL_MIDDLE = 2, PEDAL_RIGHT = 4;
  var PEDAL_HOLD_MS = 1000;

  // Bitmask of the pedals held down from one input report's bytes (Uint8Array or array).
  function pedalMask(bytes) {
    var m = 0;
    for (var i = 0; i < Math.min(bytes.length, 4); i++) m |= (bytes[i] & 0xff) << (8 * i);
    return m >>> 0;
  }

  function createPedalState() { return { mask: 0, down: {}, held: {} }; }

  function pedalEvent(key, name) {
    return { key: key, code: key === ' ' ? 'Space' : '', repeat: false, pedal: name };
  }

  // Slate key events for a new input report (mask at time t, ms); updates ps.
  function pedalReport(ps, mask, t) {
    var out = [], prev = ps.mask;
    var down = mask & ~prev, up = prev & ~mask;
    if (down & PEDAL_MIDDLE) out.push(pedalEvent(' ', 'middle'));
    [PEDAL_LEFT, PEDAL_RIGHT].forEach(function (bit) {
      if (down & bit) { ps.down[bit] = t; ps.held[bit] = false; }
      if (up & bit) {
        if (ps.down[bit] !== undefined && !ps.held[bit] && t - ps.down[bit] < PEDAL_HOLD_MS) {
          out.push(pedalEvent(bit === PEDAL_LEFT ? 'ArrowLeft' : 'ArrowRight', bit === PEDAL_LEFT ? 'left' : 'right'));
        }
        delete ps.down[bit]; delete ps.held[bit];
      }
    });
    ps.mask = mask;
    return out;
  }

  // Slate key events of side pedals held down for PEDAL_HOLD_MS by time t (called every
  // frame and on each report): one per hold, Esc while REC, D otherwise.
  function pedalHold(ps, t, status) {
    var out = [];
    [PEDAL_LEFT, PEDAL_RIGHT].forEach(function (bit) {
      if (ps.down[bit] !== undefined && !ps.held[bit] && t - ps.down[bit] >= PEDAL_HOLD_MS) {
        ps.held[bit] = true;
        out.push(pedalEvent(status === 'REC' ? 'Escape' : 'd', bit === PEDAL_LEFT ? 'left held' : 'right held'));
      }
    });
    return out;
  }

  var api = {
    STATUSES: STATUSES, STATION_RE: STATION_RE, SID_RE: SID_RE, ALNUM_RE: ALNUM_RE,
    CLOCK_RE: CLOCK_RE, SEPARATOR_RE: SEPARATOR_RE, DEBOUNCE_MS: DEBOUNCE_MS,
    tauUnits: tauUnits, encodeClock: encodeClock, encodeSeparator: encodeSeparator,
    parsePayload: parsePayload, makeSid: makeSid, parseParams: parseParams,
    createState: createState, keyAction: keyAction, handleKey: handleKey,
    separatorPayload: separatorPayload, median: median,
    separatorVisible: separatorVisible, SEPARATOR_HOLD_SEC: SEPARATOR_HOLD_SEC,
    CAMERA_FPS: CAMERA_FPS, K_MIN_FRAMES: K_MIN_FRAMES, K_MAX_FRAMES: K_MAX_FRAMES,
    POOR_COVERAGE_SEC: POOR_COVERAGE_SEC, estimateRefreshHz: estimateRefreshHz,
    coverageTime: coverageTime, chooseK: chooseK, describeK: describeK, syncWarning: syncWarning,
    PEDAL_FILTERS: PEDAL_FILTERS, PEDAL_HOLD_MS: PEDAL_HOLD_MS, pedalMask: pedalMask,
    createPedalState: createPedalState, pedalReport: pedalReport, pedalHold: pedalHold,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.SlateLogic = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
