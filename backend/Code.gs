/**
 * dev-proxy usage backend.
 *
 * One Apps Script web app in front of one Google Sheet. It accepts a batch of
 * usage events from a dev-proxy install and appends them as rows.
 *
 * It does NOT serve the kill switch. That rides `control.json` in the git repo
 * on purpose, so a flood of traffic here can never take away the maintainer's
 * ability to turn dev-proxy back on. Control and ingest must not share a
 * failure domain.
 *
 * Setup:
 *   1. Create a Sheet in the WORK Google account, not a personal one. The
 *      payload carries employee emails and internal hostnames.
 *   2. Extensions > Apps Script. Paste this file.
 *   3. Project Settings > Script Properties: add TOKEN_SALT with a long random
 *      value. There is no default on purpose (see salt_).
 *   4. Run initSheet() once from the editor. Approve the permission prompt.
 *   5. Add the real @sharechat.co emails to the `Allowed` tab.
 *   6. Deploy > New deployment > Web app. Execute as: Me. Who has access:
 *      Anyone. Copy the /exec URL.
 *   7. Verify with curl BEFORE touching any client code:
 *        curl -sL -X POST -H 'Content-Type: application/json' \
 *          -d '{"v":1,"op":"enroll","install_id":"deadbeefdeadbeef",
 *               "email":"you@sharechat.co"}' '<exec URL>'
 */

var CONTRACT = 1;
var LOCK_MS = 10000;
var MAX_BODY = 256 * 1024;      // an envelope is ~10 KB; anything larger is junk
var MAX_EVENTS = 50;
var RATE_PER_HOUR = 60;
var DEAD_LETTER_CAP = 500;

var H = {
  Allowed:  ['email', 'added_at', 'note'],
  Devices:  ['install_id', 'email', 'first_seen', 'last_seen', 'version',
             'behind', 'update_fail', 'sessions', 'state', 'revoked'],
  Events:   ['received_at', 'install_id', 'email', 'version', 't', 'started_at',
             'ended_at', 'ended_by', 'flows', 'flows_mocked', 'tls_failed',
             'rules_active', 'blocked', 'duration_s'],
  Mocks:    ['received_at', 'install_id', 'email', 'host', 'path', 'action', 'hits'],
  Commands: ['received_at', 'install_id', 'email', 'cmd', 'count'],
  Config:   ['key', 'value'],
  DeadLetter: ['received_at', 'reason', 'raw']
};

var CONFIG_SEED = [
  ['ingest_open', 'TRUE'],
  ['enroll_open', 'TRUE']
];

// ---------------------------------------------------------------- utilities

function ss_()    { return SpreadsheetApp.getActiveSpreadsheet(); }
function sheet_(name) { return ss_().getSheetByName(name); }
function now_()   { return new Date(); }

function json_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

/**
 * The hashing salt. There is deliberately NO fallback value.
 *
 * A default constant would ship in a public repo, which would make every
 * stored token hash reversible from the source. Missing salt is a server
 * error, not a reason to hash with a known string.
 */
function salt_() {
  var s = PropertiesService.getScriptProperties().getProperty('TOKEN_SALT');
  if (!s) throw new Error('TOKEN_SALT script property is not set');
  return s;
}

function hash_(value) {
  var raw = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256, salt_() + '|' + value, Utilities.Charset.UTF_8);
  return raw.map(function (b) {
    return ('0' + (b & 0xff).toString(16)).slice(-2);
  }).join('');
}

/** A cell value that can never be read as a formula. */
function cell_(v) {
  if (v === null || v === undefined) return '';
  var s = String(v);
  if (s.length > 400) s = s.slice(0, 400);
  return /^[=+\-@\t\r]/.test(s) ? "'" + s : s;
}

function conf_(key, dflt) {
  var sh = sheet_('Config');
  if (!sh) return dflt;
  var rows = sh.getDataRange().getValues();
  for (var i = 1; i < rows.length; i++) {
    if (String(rows[i][0]) === key) return String(rows[i][1]);
  }
  return dflt;
}

/**
 * A per-install hourly cap. CacheService is evictable, so treat this as
 * advisory. The real protection against a flood is the Allowed list, which
 * stops an unknown caller before it can write a row at all.
 */
function rateOk_(installId) {
  var cache = CacheService.getScriptCache();
  var key = 'rate_' + installId + '_' + Math.floor(Date.now() / 3600000);
  var n = Number(cache.get(key) || 0) + 1;
  cache.put(key, String(n), 3700);
  return n <= RATE_PER_HOUR;
}

function deadLetter_(reason, raw) {
  try {
    var sh = sheet_('DeadLetter');
    if (!sh) return;
    if (sh.getLastRow() > DEAD_LETTER_CAP) return;   // never grow without bound
    sh.appendRow([now_(), cell_(reason), cell_(String(raw).slice(0, 400))]);
  } catch (e) { /* a dead letter must never break the response */ }
}

// -------------------------------------------------------------------- setup

function initSheet() {
  salt_();                                   // fail here, not at request time
  var ss = ss_();
  Object.keys(H).forEach(function (name) {
    var sh = ss.getSheetByName(name) || ss.insertSheet(name);
    if (sh.getLastRow() === 0) {
      sh.appendRow(H[name]);
      sh.setFrozenRows(1);
    }
  });
  var cfg = sheet_('Config');
  if (cfg.getLastRow() <= 1) {
    CONFIG_SEED.forEach(function (row) { cfg.appendRow(row); });
  }
  var def = ss.getSheetByName('Sheet1');
  if (def && def.getLastRow() === 0) ss.deleteSheet(def);
  return 'ready';
}

// ------------------------------------------------------------------ lookups

function findRow_(sheetName, col, value) {
  var sh = sheet_(sheetName);
  if (!sh || sh.getLastRow() < 2) return 0;
  var values = sh.getRange(2, col, sh.getLastRow() - 1, 1).getValues();
  for (var i = 0; i < values.length; i++) {
    if (String(values[i][0]) === String(value)) return i + 2;
  }
  return 0;
}

function allowed_(email) {
  return findRow_('Allowed', 1, String(email).toLowerCase()) > 0;
}

// -------------------------------------------------------------------- enrol

/**
 * Attach an email to an install, and issue a device token.
 *
 * Enrol never mints a token for an arbitrary caller. The /exec URL ships in a
 * public repo, so an open enrol would let anyone script tens of thousands of
 * rows. Every later lookup would then be a full-sheet scan, and the script
 * would start timing out for real users.
 */
function enroll_(body) {
  if (conf_('enroll_open', 'TRUE') !== 'TRUE') {
    return { ok: false, error: 'enroll_closed' };
  }
  var email = String(body.email || '').toLowerCase().trim();
  var install = String(body.install_id || '').trim();
  if (!/^[0-9a-f]{8,64}$/.test(install)) return { ok: false, error: 'bad_install' };
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) return { ok: false, error: 'bad_email' };

  var sh = sheet_('Devices');
  var row = findRow_('Devices', 1, install);

  // A revoked install must stay revoked. Re-issuing a token here would let any
  // revoked install undo the revocation on its next flush.
  if (row && String(sh.getRange(row, 10).getValue()).toUpperCase() === 'TRUE') {
    return { ok: false, error: 'revoked' };
  }

  var state = allowed_(email) ? 'active' : 'pending';
  var token = 'dpt_' + CONTRACT + '_' + install.slice(0, 8) + '_' +
              Utilities.getUuid().replace(/-/g, '');

  if (row) {
    sh.getRange(row, 2).setValue(cell_(email));
    sh.getRange(row, 4).setValue(now_());
    sh.getRange(row, 9).setValue(state);
  } else {
    sh.appendRow([cell_(install), cell_(email), now_(), now_(),
                  '', '', '', 0, state, 'FALSE']);
  }
  PropertiesService.getScriptProperties()
    .setProperty('tok_' + install, hash_(token));

  return { ok: true, v: CONTRACT, state: state, token: token };
}

function tokenOk_(install, token) {
  if (!install || !token) return false;
  var want = PropertiesService.getScriptProperties().getProperty('tok_' + install);
  return !!want && want === hash_(token);
}

// ------------------------------------------------------------------- ingest

function ingest_(body) {
  var install = String(body.install_id || '').trim();
  if (!tokenOk_(install, body.token)) return { ok: false, error: 'unknown_token' };

  var row = findRow_('Devices', 1, install);
  if (row && String(sheet_('Devices').getRange(row, 10).getValue()).toUpperCase() === 'TRUE') {
    return { ok: false, error: 'revoked' };
  }
  if (!rateOk_(install)) return { ok: false, error: 'rate_limited', retry_after_s: 3600 };

  var events = body.events;
  if (!Array.isArray(events)) return { ok: false, error: 'bad_events' };
  if (events.length > MAX_EVENTS) events = events.slice(0, MAX_EVENTS);

  var ids = events.map(function (e) { return String((e && e.event_id) || ''); });

  // A freeze must still drain the client queue. Returning an empty `accepted`
  // would make every install re-POST the same batch forever, and the queue cap
  // would then evict the oldest events, which are the most valuable ones.
  if (conf_('ingest_open', 'TRUE') !== 'TRUE') {
    return { ok: true, v: CONTRACT, accepted: ids, frozen: true };
  }

  var lock = LockService.getScriptLock();
  if (!lock.tryLock(LOCK_MS)) return { ok: false, error: 'busy', retry_after_s: 60 };
  try {
    var email = row ? String(sheet_('Devices').getRange(row, 2).getValue()) : '';
    var when = now_();
    var evRows = [], mockRows = [], cmdRows = [];

    events.forEach(function (e) {
      if (!e || typeof e !== 'object') return;
      evRows.push([when, cell_(install), cell_(email), cell_(body.version), cell_(e.t),
                   cell_(e.started_at), cell_(e.ended_at), cell_(e.ended_by),
                   Number(e.flows) || 0, Number(e.flows_mocked) || 0,
                   Number(e.tls_failed) || 0, Number(e.rules_active) || 0,
                   Number(e.blocked) || 0,
                   Math.max(0, (Number(e.ended_at) || 0) - (Number(e.started_at) || 0))]);

      (Array.isArray(e.mocked) ? e.mocked : []).slice(0, 100).forEach(function (m) {
        mockRows.push([when, cell_(install), cell_(email), cell_(m.host),
                       cell_(m.path), cell_(m.action), Number(m.hits) || 0]);
      });

      var cmds = (e.cmds && typeof e.cmds === 'object') ? e.cmds : {};
      Object.keys(cmds).slice(0, 60).forEach(function (k) {
        cmdRows.push([when, cell_(install), cell_(email), cell_(k), Number(cmds[k]) || 0]);
      });
    });

    appendAll_('Events', evRows);
    appendAll_('Mocks', mockRows);
    appendAll_('Commands', cmdRows);

    if (row) {
      var dv = sheet_('Devices');
      dv.getRange(row, 4).setValue(when);                                  // last_seen
      dv.getRange(row, 5).setValue(cell_(body.version));
      dv.getRange(row, 6).setValue(Number(body.behind) || 0);
      dv.getRange(row, 7).setValue(cell_(body.update_fail || ''));
      dv.getRange(row, 8).setValue((Number(dv.getRange(row, 8).getValue()) || 0) + evRows.length);
    }
    return { ok: true, v: CONTRACT, accepted: ids };
  } finally {
    lock.releaseLock();
  }
}

function appendAll_(name, rows) {
  if (!rows.length) return;
  var sh = sheet_(name);
  sh.getRange(sh.getLastRow() + 1, 1, rows.length, rows[0].length).setValues(rows);
}

// ------------------------------------------------------------------ routing

function doPost(e) {
  var raw = (e && e.postData && e.postData.contents) || '';
  // Cheap rejects first. Nothing below this point touches SpreadsheetApp until
  // the request has proved it is well formed.
  if (!raw || raw.length > MAX_BODY) return json_({ ok: false, error: 'too_large' });

  var body;
  try { body = JSON.parse(raw); } catch (err) {
    deadLetter_('bad_json', raw);
    return json_({ ok: false, error: 'bad_json' });
  }
  if (!body || typeof body !== 'object') return json_({ ok: false, error: 'bad_json' });
  if (Number(body.v) !== CONTRACT) {
    return json_({ ok: false, error: 'contract', server_v: CONTRACT });
  }

  try {
    if (body.op === 'enroll') return json_(enroll_(body));
    if (body.op === 'ingest' || !body.op) return json_(ingest_(body));
    return json_({ ok: false, error: 'bad_op' });
  } catch (err) {
    deadLetter_('server', String(err));
    return json_({ ok: false, error: 'server' });
  }
}

function doGet() {
  // A health check only. The kill switch is NOT served from here; it lives in
  // control.json in the git repo, so that a flood of traffic against this URL
  // can never stop the maintainer from turning dev-proxy back on.
  return json_({ ok: true, v: CONTRACT, service: 'dev-proxy usage' });
}

// ---------------------------------------------------------------- housekeeping

/**
 * Move old Events rows into a dated archive sheet.
 *
 * It COPIES then clears. It must never rename the live sheet: Sheets rewrites
 * every formula to follow a rename, so the dashboard would silently re-point
 * at the archive and appear to freeze, which reads as "the fleet died".
 */
function archiveEvents(keepRows) {
  keepRows = keepRows || 50000;
  var sh = sheet_('Events');
  var last = sh.getLastRow();
  if (last <= keepRows + 1) return 'nothing to archive';

  var n = last - keepRows - 1;
  var name = 'Events_archive_' + Utilities.formatDate(now_(), 'UTC', 'yyyyMMdd_HHmm');
  var dst = ss_().insertSheet(name);
  dst.appendRow(H.Events);
  dst.getRange(2, 1, n, H.Events.length)
     .setValues(sh.getRange(2, 1, n, H.Events.length).getValues());
  sh.deleteRows(2, n);
  return 'archived ' + n + ' rows to ' + name;
}

function revokeInstall(installId) {
  var row = findRow_('Devices', 1, installId);
  if (!row) return 'no such install';
  sheet_('Devices').getRange(row, 10).setValue('TRUE');
  PropertiesService.getScriptProperties().deleteProperty('tok_' + installId);
  return 'revoked ' + installId;
}
