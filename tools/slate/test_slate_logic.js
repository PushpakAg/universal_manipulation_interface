// Tests for slate_logic.js. Run: node tools/slate/test_slate_logic.js
'use strict';
var assert = require('assert');
var path = require('path');
var L = require(path.join(__dirname, 'slate_logic.js'));

var nPass = 0, nFail = 0;
function test(name, fn) {
  try { fn(); nPass++; console.log('ok   ' + name); }
  catch (e) { nFail++; console.log('FAIL ' + name + '\n     ' + (e && e.stack || e)); }
}

var SID = 'K3F9QZ', ST = 'S4';
function key(k, extra) {
  var ev = { key: k, code: k === ' ' ? 'Space' : '', repeat: false };
  for (var x in extra || {}) ev[x] = extra[x];
  return ev;
}
var SPACE = key(' '), ESC = key('Escape'), D = key('d');
// Apply a sequence of [ev, t] and return the final result.
function run(state, steps) {
  var r = { state: state };
  steps.forEach(function (s) { r = L.handleKey(r.state, s[0], s[1]); });
  return r;
}

// --- encoding -----------------------------------------------------------------

test('tauUnits: 0.1 ms units, rounded', function () {
  assert.strictEqual(L.tauUnits(0), 0);
  assert.strictEqual(L.tauUnits(12345.6789), 123457);
  assert.strictEqual(L.tauUnits(12345.64), 123456);
  assert.strictEqual(L.tauUnits(16.66), 167);
  assert.throws(function () { L.tauUnits(-1); });
  assert.throws(function () { L.tauUnits(NaN); });
});

test('encodeClock: spec example and regex', function () {
  var s = L.encodeClock(SID, ST, 12345678.9, 1765190000123);
  assert.strictEqual(s, 'C/K3F9QZ/S4/123456789/1765190000123');
  assert.ok(L.CLOCK_RE.test(s));
  assert.ok(L.ALNUM_RE.test(s));
  assert.strictEqual(L.encodeClock(SID, 'ABCDEFGH', 0, 0), 'C/K3F9QZ/ABCDEFGH/0/0');
  assert.strictEqual(L.encodeClock(SID, ST, 1.04, 1765190000123.4), 'C/K3F9QZ/S4/10/1765190000123');
});

test('encodeClock: rejects bad SID / station / tau', function () {
  assert.throws(function () { L.encodeClock('k3f9qz', ST, 0, 0); });
  assert.throws(function () { L.encodeClock('K3F9Q', ST, 0, 0); });
  assert.throws(function () { L.encodeClock(SID, 's4', 0, 0); });
  assert.throws(function () { L.encodeClock(SID, 'ABCDEFGHI', 0, 0); });
  assert.throws(function () { L.encodeClock(SID, '', 0, 0); });
  assert.throws(function () { L.encodeClock(SID, 'S/4', 0, 0); });
  assert.throws(function () { L.encodeClock(SID, ST, -0.1, 0); });
});

test('encodeSeparator: spec example and every status', function () {
  assert.strictEqual(L.encodeSeparator(SID, ST, 12, 7, 12340000, null, 'REC'),
    'E/K3F9QZ/S4/12/7/123400000/-/REC');
  var cases = [
    [0, 0, null, null, 'IDLE', 'E/K3F9QZ/S4/0/0/-/-/IDLE'],
    [1, 3, 100.04, null, 'REC', 'E/K3F9QZ/S4/1/3/1000/-/REC'],
    [1, 3, 100.04, 2100.06, 'DONE', 'E/K3F9QZ/S4/1/3/1000/21001/DONE'],
    [1, 3, 100.04, 2100.06, 'DISCARD', 'E/K3F9QZ/S4/1/3/1000/21001/DISCARD'],
  ];
  cases.forEach(function (c) {
    var s = L.encodeSeparator(SID, ST, c[0], c[1], c[2], c[3], c[4]);
    assert.strictEqual(s, c[5]);
    assert.ok(L.SEPARATOR_RE.test(s), s);
    assert.ok(L.ALNUM_RE.test(s), s);
  });
});

test('encodeSeparator: rejects inconsistent fields', function () {
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, null, null, 'IDLE'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 0, 0, 5, null, 'IDLE'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 0, 0, 5, null, 'REC'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, null, null, 'REC'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, 5, 6, 'REC'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, 5, null, 'DONE'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, 5, null, 'DISCARD'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, -1, 5, 6, 'DONE'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1.5, 0, 5, 6, 'DONE'); });
  assert.throws(function () { L.encodeSeparator(SID, ST, 1, 0, 5, 6, 'END'); });
});

test('parsePayload round trip; non-slate text -> null', function () {
  var c = L.parsePayload(L.encodeClock(SID, ST, 1234.56, 1765190000123));
  assert.deepStrictEqual(c, { kind: 'clock', sid: SID, station: ST, tau: 1234.6, unix_ms: 1765190000123 });
  var e = L.parsePayload(L.encodeSeparator(SID, ST, 2, 5, 10, 20.05, 'DONE'));
  assert.deepStrictEqual(e, { kind: 'separator', sid: SID, station: ST, episode: 2, task: 5,
    tau_start: 10, tau_end: 20.1, status: 'DONE' });
  assert.strictEqual(L.parsePayload('hello'), null);
  assert.strictEqual(L.parsePayload('C/K3F9QZ/S4/12/'), null);
  assert.strictEqual(L.parsePayload('E/K3F9QZ/S4/1/0/-/-/PAUSE'), null);
});

test('makeSid: 6 chars [0-9A-Z], covers the charset, uses rand', function () {
  var seen = {};
  for (var i = 0; i < 2000; i++) {
    var s = L.makeSid();
    assert.ok(L.SID_RE.test(s), s);
    for (var j = 0; j < s.length; j++) seen[s[j]] = 1;
  }
  assert.strictEqual(Object.keys(seen).length, 36);
  assert.strictEqual(L.makeSid(function () { return 0; }), '000000');
  assert.strictEqual(L.makeSid(function () { return 0.999999999; }), 'ZZZZZZ');
});

test('parseParams: defaults, station, k, tasks, module, errors', function () {
  var p = L.parseParams('');
  assert.strictEqual(p.station, 'S1'); assert.strictEqual(p.k, null);   // null: automatic K
  assert.strictEqual(p.fps, 60000 / 1001);
  assert.deepStrictEqual(p.tasks, []); assert.strictEqual(p.module, null);
  assert.deepStrictEqual(p.errors, []);
  p = L.parseParams('?station=s4&k=2&tasks=pour%20water,fold+towel,%20stack%20cups&module=12');
  assert.strictEqual(p.station, 'S4'); assert.strictEqual(p.k, 2);
  assert.deepStrictEqual(p.tasks, ['pour water', 'fold towel', 'stack cups']);
  assert.strictEqual(p.module, 12);
  assert.deepStrictEqual(L.parseParams('?tasks=3').tasks, ['', '', '']);
  assert.strictEqual(L.parseParams('?station=st-4').errors.length, 1);
  assert.strictEqual(L.parseParams('?station=ABCDEFGHI').errors.length, 1);
  assert.strictEqual(L.parseParams('?k=0').errors.length, 1);
  assert.strictEqual(L.parseParams('?k=1.5').errors.length, 1);
  assert.strictEqual(L.parseParams('?fps=50').fps, 50);
  assert.strictEqual(L.parseParams('?fps=30000/1001').fps, 30000 / 1001);
  assert.strictEqual(L.parseParams('?fps=119.88').fps, 119.88);
  ['?fps=0', '?fps=abc', '?fps=60/0', '?fps=-60', '?fps=1/2/3'].forEach(function (q) {
    assert.strictEqual(L.parseParams(q).errors.length, 1, q);
  });
});

// --- refresh rate / automatic K -------------------------------------------------

test('parseParams: hold (separator QR seconds after a key)', function () {
  assert.strictEqual(L.parseParams('').hold, 10);
  assert.strictEqual(L.parseParams('?hold=0').hold, 0);
  assert.strictEqual(L.parseParams('?hold=2.5').hold, 2.5);
  ['?hold=-1', '?hold=x', '?hold=Infinity'].forEach(function (q) {
    assert.strictEqual(L.parseParams(q).errors.length, 1, q);
  });
});

test('separatorVisible: hidden before the first key, shown hold s after Space / Esc / D', function () {
  var s0 = L.createState(2);
  assert.strictEqual(L.separatorVisible(s0, 5000, 10), false);
  assert.strictEqual(L.separatorVisible(s0, 5000, 0), true);         // 0 = always
  var r = run(s0, [[SPACE, 1000]]);                                     // REC at 1 s
  assert.strictEqual(L.separatorVisible(r.state, 1000, 10), true);
  assert.strictEqual(L.separatorVisible(r.state, 10999, 10), true);
  assert.strictEqual(L.separatorVisible(r.state, 11000, 10), false);
  r = run(r.state, [[key('ArrowRight'), 20000]]);                       // task select: rejected while REC, no re-show
  assert.strictEqual(L.separatorVisible(r.state, 20000, 10), false);
  r = run(r.state, [[SPACE, 30000]]);                                   // DONE: shown again
  assert.strictEqual(L.separatorVisible(r.state, 39000, 10), true);
  r = run(r.state, [[D, 45000]]);                                       // DISCARD: shown again
  assert.strictEqual(L.separatorVisible(r.state, 54000, 10), true);
  assert.strictEqual(L.separatorVisible(r.state, 55000, 10), false);
  var s1 = run(L.createState(2), [[SPACE, 1000], [SPACE, 5000]]).state;
  var s2 = run(s1, [[key('ArrowRight'), 20000]]).state;                 // task select after DONE: no re-show
  assert.strictEqual(L.separatorVisible(s2, 20000, 10), false);
});

test('estimateRefreshHz: rate from rAF timestamps, dropped frames, 0.1 ms quantization', function () {
  function stamps(hz, n, drop) {
    var ts = [], t = 1234.5;
    for (var i = 0; i < n; i++) {
      if (!drop || drop.indexOf(i) < 0) ts.push(Math.round(t * 10) / 10);   // 0.1 ms quantized
      t += 1000 / hz;
    }
    return ts;
  }
  assert.ok(Math.abs(L.estimateRefreshHz(stamps(144, 200)) - 144) < 0.01);
  assert.ok(Math.abs(L.estimateRefreshHz(stamps(60000 / 1001, 90)) - 59.94) < 0.01);
  assert.ok(Math.abs(L.estimateRefreshHz(stamps(60, 90)) - 60) < 0.01);
  assert.ok(Math.abs(L.estimateRefreshHz(stamps(144, 200, [50, 51, 120])) - 144) < 0.01);
  assert.ok(isNaN(L.estimateRefreshHz(stamps(144, 10))));
});

test('coverageTime: phase sweep against a 59.94 fps camera', function () {
  var F = L.CAMERA_FPS;
  var c60 = L.coverageTime(60, 3, F);
  assert.ok(c60 > 13 && c60 < 17, c60);                         // ~16 s full sweep
  assert.ok(L.coverageTime(144, 7, F) < 1.5);
  assert.ok(L.coverageTime(144, 5, F) < 1.5);
  assert.ok(L.coverageTime(144, 6, F) > 5);
  assert.ok(L.coverageTime(165, 7, F) < 1.5);
  assert.ok(L.coverageTime(75, 3, F) < 3);
  assert.ok(L.coverageTime(100, 5, F) > 10);
  assert.ok(L.coverageTime(120, 6, F) > 10);
  assert.strictEqual(L.coverageTime(60000 / 1001, 3, F), Infinity);   // never
  assert.strictEqual(L.coverageTime(60, 3, F, 1, 5), Infinity);       // not within maxSec
  assert.ok(L.coverageTime(144, 7, 50) < 3);                           // other camera rates
});

test('chooseK: fastest coverage with 2-3.6 camera frames per code', function () {
  var F = L.CAMERA_FPS;
  var expect = { 60: 3, 75: 4, 90: 5, 100: 6, 120: 7, 144: 7, 165: 7, 240: 13 };
  Object.keys(expect).forEach(function (hz) {
    var c = L.chooseK(Number(hz), F);
    assert.strictEqual(c.k, expect[hz], hz + ' Hz: K=' + c.k);
    assert.ok(c.framesPerCode >= 2 && c.framesPerCode <= 3.6, hz);
    c.candidates.forEach(function (x) { assert.ok(x.coverageSec >= c.coverageSec - 0.3 - 1e-9, hz); });
  });
  var c = L.chooseK(144, F);
  assert.ok(Math.abs(c.codesPerSec - 144 / 7) < 1e-9 && !c.poor && L.syncWarning(c) === '');
  assert.ok(L.chooseK(143.98, F).k === 7);                       // a real "144 Hz" mode
  c = L.chooseK(60, F);
  assert.ok(c.poor);
  assert.ok(/^60 Hz screen: sync needs ~15 s of clock in view per camera; use a 144 Hz screen$/.test(L.syncWarning(c)),
    L.syncWarning(c));
  c = L.chooseK(60000 / 1001, F);
  assert.strictEqual(c.k, 3); assert.strictEqual(c.coverageSec, Infinity); assert.ok(c.poor);
  assert.ok(/^59\.94 Hz screen.*never/.test(L.syncWarning(c)), L.syncWarning(c));
  assert.ok(L.chooseK(120, F).poor && !L.chooseK(75, F).poor);
  // no K in range (very slow screen): period closest to 50 ms
  c = L.chooseK(30, F);
  assert.ok(c.candidates.length === 0 && c.k === 2 && c.poor, JSON.stringify(c));
  // other camera rate: 50 fps
  c = L.chooseK(144, 50);
  assert.ok(c.framesPerCode >= 2 && c.framesPerCode <= 3.6 && !c.poor, JSON.stringify(c));
});

test('describeK: explicit k', function () {
  var c = L.describeK(144, 6, L.CAMERA_FPS);
  assert.strictEqual(c.k, 6); assert.ok(c.poor && /^144 Hz screen K=6: sync needs ~\d+ s.*automatic K=7$/.test(L.syncWarning(c)), L.syncWarning(c));
  c = L.describeK(144, 2, L.CAMERA_FPS);                          // 0.83 frames per code
  assert.ok(c.poor && /camera frames per code/.test(L.syncWarning(c)), L.syncWarning(c));
  assert.ok(!L.describeK(144, 7, L.CAMERA_FPS).poor);
});

// --- state machine ------------------------------------------------------------

test('initial state: IDLE, N=0, separator payload', function () {
  var s = L.createState(3);
  assert.strictEqual(s.status, 'IDLE'); assert.strictEqual(s.episode, 0);
  assert.strictEqual(s.selected, 1);
  assert.strictEqual(L.separatorPayload(SID, ST, s), 'E/K3F9QZ/S4/0/0/-/-/IDLE');
  assert.strictEqual(L.createState(0).selected, 0);
});

test('IDLE --Space--> REC (N+1, TS = now, TASK = selected)', function () {
  var r = L.handleKey(L.createState(3), SPACE, 1000);
  assert.ok(r.accepted);
  assert.strictEqual(r.state.status, 'REC'); assert.strictEqual(r.state.episode, 1);
  assert.strictEqual(r.state.ts, 1000); assert.strictEqual(r.state.te, null);
  assert.strictEqual(r.state.task, 1);
  assert.strictEqual(L.separatorPayload(SID, ST, r.state), 'E/K3F9QZ/S4/1/1/10000/-/REC');
});

test('REC --Space--> DONE (TE = now)', function () {
  var r = run(L.createState(3), [[SPACE, 1000], [SPACE, 5000.25]]);
  assert.ok(r.accepted);
  assert.strictEqual(r.state.status, 'DONE'); assert.strictEqual(r.state.episode, 1);
  assert.strictEqual(r.state.ts, 1000); assert.strictEqual(r.state.te, 5000.25);
  assert.strictEqual(L.separatorPayload(SID, ST, r.state), 'E/K3F9QZ/S4/1/1/10000/50003/DONE');
});

test('REC --Esc--> DISCARD (TE = now)', function () {
  var r = run(L.createState(3), [[SPACE, 1000], [ESC, 1700]]);
  assert.ok(r.accepted);
  assert.strictEqual(r.state.status, 'DISCARD');
  assert.strictEqual(r.state.ts, 1000); assert.strictEqual(r.state.te, 1700);
  assert.strictEqual(L.separatorPayload(SID, ST, r.state), 'E/K3F9QZ/S4/1/1/10000/17000/DISCARD');
});

test('DONE --D--> DISCARD (same N, TS, TE); also uppercase D', function () {
  [D, key('D')].forEach(function (dk) {
    var r = run(L.createState(3), [[SPACE, 1000], [SPACE, 5000], [dk, 9000]]);
    assert.ok(r.accepted);
    assert.strictEqual(r.state.status, 'DISCARD'); assert.strictEqual(r.state.episode, 1);
    assert.strictEqual(r.state.ts, 1000); assert.strictEqual(r.state.te, 5000);
  });
});

test('DONE --Space--> REC N+1; DISCARD --Space--> REC N+1', function () {
  var r = run(L.createState(3), [[SPACE, 1000], [SPACE, 5000], [SPACE, 6000]]);
  assert.strictEqual(r.state.status, 'REC'); assert.strictEqual(r.state.episode, 2);
  assert.strictEqual(r.state.ts, 6000); assert.strictEqual(r.state.te, null);
  r = run(L.createState(3), [[SPACE, 1000], [ESC, 2000], [SPACE, 3000]]);
  assert.strictEqual(r.state.status, 'REC'); assert.strictEqual(r.state.episode, 2);
  r = run(L.createState(3), [[SPACE, 1000], [SPACE, 2000], [D, 3000], [SPACE, 4000]]);
  assert.strictEqual(r.state.status, 'REC'); assert.strictEqual(r.state.episode, 2);
});

test('keys that do not apply are ignored (state unchanged)', function () {
  var idle = L.createState(3);
  [ESC, D].forEach(function (k) {
    var r = L.handleKey(idle, k, 1000);
    assert.ok(!r.accepted); assert.strictEqual(r.state, idle);
  });
  var rec = run(idle, [[SPACE, 1000]]).state;
  var r = L.handleKey(rec, D, 5000);
  assert.ok(!r.accepted); assert.strictEqual(r.state, rec);
  var disc = run(rec, [[ESC, 2000]]).state;
  [ESC, D].forEach(function (k) {
    var r2 = L.handleKey(disc, k, 9000);
    assert.ok(!r2.accepted); assert.strictEqual(r2.state, disc);
  });
  var done = run(idle, [[SPACE, 1000], [SPACE, 2000]]).state;
  r = L.handleKey(done, ESC, 9000);
  assert.ok(!r.accepted); assert.strictEqual(r.state, done);
  r = L.handleKey(idle, key('x'), 1000);
  assert.ok(!r.accepted); assert.strictEqual(r.action, null);
});

test('debounce: Space/Esc/D within 0.5 s of the previous accepted one ignored', function () {
  var s0 = L.createState(3);
  var r = run(s0, [[SPACE, 1000], [SPACE, 1499.9]]);
  assert.strictEqual(r.state.status, 'REC'); assert.ok(!r.accepted); assert.strictEqual(r.reason, 'debounce');
  r = run(s0, [[SPACE, 1000], [SPACE, 1500]]);
  assert.strictEqual(r.state.status, 'DONE'); assert.ok(r.accepted);
  r = run(s0, [[SPACE, 1000], [ESC, 1200]]);
  assert.strictEqual(r.state.status, 'REC');
  r = run(s0, [[SPACE, 1000], [SPACE, 2000], [D, 2400]]);
  assert.strictEqual(r.state.status, 'DONE');
  // ignored keypresses do not extend the window
  r = run(s0, [[SPACE, 1000], [SPACE, 1400], [SPACE, 1600]]);
  assert.strictEqual(r.state.status, 'DONE'); assert.strictEqual(r.state.te, 1600);
  // first keypress at t = 0 is accepted
  r = L.handleKey(s0, SPACE, 0);
  assert.ok(r.accepted);
});

test('auto-repeat ignored', function () {
  var s0 = L.createState(3);
  var r = L.handleKey(s0, key(' ', { repeat: true }), 5000);
  assert.ok(!r.accepted); assert.strictEqual(r.reason, 'auto-repeat');
  r = L.handleKey(s0, key('ArrowRight', { repeat: true }), 5000);
  assert.ok(!r.accepted);
});

test('task selection: arrows wrap over 0..n, digits select 0..n', function () {
  var s = L.createState(3);                       // selected 1
  var r = L.handleKey(s, key('ArrowRight'), 10);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 2);
  r = run(s, [[key('ArrowRight'), 10], [key('ArrowRight'), 11], [key('ArrowRight'), 12]]);
  assert.strictEqual(r.state.selected, 0);        // 1 -> 2 -> 3 -> 0
  r = run(s, [[key('ArrowLeft'), 10]]);
  assert.strictEqual(r.state.selected, 0);
  r = run(s, [[key('ArrowLeft'), 10], [key('ArrowLeft'), 11]]);
  assert.strictEqual(r.state.selected, 3);
  r = L.handleKey(s, key('3'), 10);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 3);
  r = L.handleKey(s, key('0'), 10);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 0);
  r = L.handleKey(s, key('4'), 10);
  assert.ok(!r.accepted); assert.strictEqual(r.state.selected, 1);
  r = L.handleKey(s, key('1'), 10);
  assert.ok(!r.accepted);                         // already selected: no beep
  r = L.handleKey(L.createState(0), key('ArrowRight'), 10);
  assert.ok(!r.accepted);                         // no tasks configured
});

test('task selection: not while REC; allowed in IDLE, DONE, DISCARD', function () {
  var rec = run(L.createState(3), [[SPACE, 1000]]).state;
  ['ArrowLeft', 'ArrowRight', '2', '0'].forEach(function (k) {
    var r = L.handleKey(rec, key(k), 5000);
    assert.ok(!r.accepted); assert.strictEqual(r.state, rec);
  });
  var done = run(rec, [[SPACE, 2000]]).state;
  var r = L.handleKey(done, key('2'), 3000);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 2);
  var disc = run(rec, [[ESC, 2000]]).state;
  r = L.handleKey(disc, key('ArrowRight'), 3000);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 2);
});

test('task selection does not change the shown episode; next episode uses it', function () {
  var done = run(L.createState(3), [[SPACE, 1000], [SPACE, 2000]]).state;
  var before = L.separatorPayload(SID, ST, done);
  var r = L.handleKey(done, key('3'), 2100);
  assert.strictEqual(L.separatorPayload(SID, ST, r.state), before);
  r = L.handleKey(r.state, SPACE, 2600);
  assert.strictEqual(r.state.episode, 2); assert.strictEqual(r.state.task, 3);
  // and D on the old episode still keeps its task
  var r2 = run(done, [[key('3'), 2100], [D, 2600]]);
  assert.strictEqual(r2.state.status, 'DISCARD'); assert.strictEqual(r2.state.task, 1);
});

test('task keys are not debounced and do not arm the debounce', function () {
  var r = run(L.createState(3), [[key('2'), 1000], [SPACE, 1100]]);
  assert.ok(r.accepted); assert.strictEqual(r.state.status, 'REC'); assert.strictEqual(r.state.task, 2);
  r = run(L.createState(3), [[SPACE, 1000], [SPACE, 1600], [key('3'), 1700]]);
  assert.ok(r.accepted); assert.strictEqual(r.state.selected, 3);
});

test('full session: payloads all match the separator regex, N increments', function () {
  var s = L.createState(2), t = 0, steps = [
    [SPACE, 'REC', 1], [SPACE, 'DONE', 1], [D, 'DISCARD', 1], [key('2'), 'DISCARD', 1],
    [SPACE, 'REC', 2], [ESC, 'DISCARD', 2], [SPACE, 'REC', 3], [SPACE, 'DONE', 3],
  ];
  steps.forEach(function (st) {
    t += 1000;
    var r = L.handleKey(s, st[0], t);
    assert.ok(r.accepted);
    s = r.state;
    assert.strictEqual(s.status, st[1]); assert.strictEqual(s.episode, st[2]);
    var p = L.separatorPayload(SID, ST, s);
    assert.ok(L.SEPARATOR_RE.test(p), p);
    var q = L.parsePayload(p);
    assert.strictEqual(q.status, s.status); assert.strictEqual(q.episode, s.episode);
  });
});

test('keyAction normalization', function () {
  assert.strictEqual(L.keyAction({ key: ' ', code: 'Space' }), 'space');
  assert.strictEqual(L.keyAction({ key: 'Unidentified', code: 'Space' }), 'space');
  assert.strictEqual(L.keyAction({ key: 'Escape' }), 'esc');
  assert.strictEqual(L.keyAction({ key: 'D' }), 'discard');
  assert.strictEqual(L.keyAction({ key: '7', code: 'Numpad7' }), 'digit7');
  assert.strictEqual(L.keyAction({ key: 'Enter' }), null);
});

test('median', function () {
  assert.strictEqual(L.median([3, 1, 2]), 2);
  assert.strictEqual(L.median([4, 1, 2, 3]), 2.5);
  assert.ok(isNaN(L.median([])));
});

// --- foot pedal ---------------------------------------------------------------

test('pedalMask: bitmask of the pedals held down', function () {
  assert.strictEqual(L.pedalMask(new Uint8Array([0, 0])), 0);
  assert.strictEqual(L.pedalMask(new Uint8Array([2, 0])), 2);      // middle
  assert.strictEqual(L.pedalMask(new Uint8Array([5, 0])), 5);      // left + right
  assert.strictEqual(L.pedalMask([0, 1]), 256);
});

// Drive the slate with pedal reports: [mask, t] steps, holds checked at each step time.
function pedals(state, steps) {
  var ps = L.createPedalState(), s = state, keys = [];
  steps.forEach(function (st) {
    var evs = L.pedalHold(ps, st[1], s.status).concat(L.pedalReport(ps, st[0], st[1]));
    evs.forEach(function (ev) { keys.push(ev.key); s = L.handleKey(s, ev, st[1]).state; });
  });
  return { state: s, keys: keys };
}

test('pedal: middle press starts and ends, release does nothing', function () {
  var r = pedals(L.createState(2), [[2, 1000], [0, 1100], [2, 5000], [2, 5100], [0, 5200]]);
  assert.deepStrictEqual(r.keys, [' ', ' ']);
  assert.strictEqual(r.state.status, 'DONE'); assert.strictEqual(r.state.ts, 1000); assert.strictEqual(r.state.te, 5000);
});

test('pedal: side taps pick the task, not while REC', function () {
  // 3 tasks, task 1 selected at the start: right, right, left -> 2, 3, 2
  var r = pedals(L.createState(3), [[4, 100], [0, 300], [4, 500], [0, 700], [1, 900], [0, 1000]]);
  assert.deepStrictEqual(r.keys, ['ArrowRight', 'ArrowRight', 'ArrowLeft']);
  assert.strictEqual(r.state.selected, 2);
  // the pedal wraps over the tasks only (3 -> 1, 1 -> 3), never to 0 (no task)
  r = pedals(L.createState(3), [[4, 100], [0, 200], [4, 300], [0, 400], [4, 500], [0, 600]]);
  assert.strictEqual(r.state.selected, 1);
  r = pedals(L.createState(3), [[1, 100], [0, 200]]);
  assert.strictEqual(r.state.selected, 3);
  r = pedals(L.createState(3), [[4, 100], [0, 200], [2, 1000], [0, 1100], [4, 1500], [0, 1600], [2, 3000], [0, 3100]]);
  assert.strictEqual(r.state.task, 2);                  // the task when the episode started
  assert.strictEqual(r.state.selected, 2);              // the tap during REC changed nothing
});

test('pedal: a side pedal held 1 s cancels while REC, discards after DONE; a tap never does', function () {
  // start, hold left 1.2 s: cancelled (Esc at the hold time)
  var r = pedals(L.createState(1), [[2, 1000], [0, 1100], [1, 3000], [1, 4000], [0, 4200]]);
  assert.strictEqual(r.state.status, 'DISCARD'); assert.deepStrictEqual(r.keys, [' ', 'Escape']);
  // start, end, hold right: discarded, one discard per hold
  r = pedals(L.createState(1), [[2, 1000], [0, 1100], [2, 3000], [0, 3100], [4, 4000], [4, 5000], [4, 6000], [0, 6100]]);
  assert.strictEqual(r.state.status, 'DISCARD'); assert.deepStrictEqual(r.keys, [' ', ' ', 'd']);
  // start, end, tap right: still DONE (only the task changes)
  r = pedals(L.createState(2), [[2, 1000], [0, 1100], [2, 3000], [0, 3100], [4, 4000], [0, 4300]]);
  assert.strictEqual(r.state.status, 'DONE'); assert.strictEqual(r.state.selected, 2);
});

test('pedal: device filter', function () {
  assert.ok(L.PEDAL_FILTERS[0].vendorId === 0x05f3 && L.PEDAL_FILTERS[0].productId === 0x00ff);
});

console.log('\n' + nPass + ' passed, ' + nFail + ' failed');
process.exit(nFail ? 1 : 0);
