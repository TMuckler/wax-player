.pragma library

// Model.js — the logic behind Wax's QML, kept free of Qt objects so node
// can test it (tests/model.test.cjs).

var PLUGIN_ID = "local.wax.player"

// The version this code is, kept equal to manifest.json's by a test. The
// shell's plugin reload reuses the QML it compiled before (it never clears
// its component cache), so a Service still running older code after an
// update sees a newer manifest on disk than this: it then asks for a shell
// restart instead of leaving the panel on "Starting Wax".
var CODE_VERSION = "2.3.6"

function engineLineWhileDown(manifestVersion) {
  return manifestVersion !== "" && manifestVersion !== CODE_VERSION
    ? "Wax was updated. Restart the shell to finish" : "Starting Wax"
}

function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)) }

// ---------------------------------------------------------------- bridge lifecycle (Service.qml)

// H1: the shell must keep trying to bring the bridge back — after it never
// answers, and after it answers, then drops — but never in a tight loop.
// Same backoff either way: double the delay (capped), and give the unit at
// least this long to show up on the socket before trying again.
function nextRetryDelay(current) { return Math.min(30000, (Number(current) || 1000) * 2) }
function retryTimerInterval(delay) { return Math.max(3000, Number(delay) || 0) }

// H2: a launch key + manifest version this session has already asked the
// bridge to restart for is never asked again — a bridge that keeps
// reporting a mismatch (a forgotten version bump, for instance) gets one
// restart, not a loop.
function restartTag(envKey, version) { return String(envKey) + "@" + String(version) }
function shouldRestartForStale(staleKey, staleVersion, lastTag, tag) {
  return (staleKey || staleVersion) && lastTag !== tag
}

// Where the song is now: the last pushed position plus the time since,
// while it plays. The page pushes on changes only; this fills the gaps.
function positionAt(player, nowMs) {
  if (!player || !player.trackId) return 0
  var pos = Number(player.position) || 0
  if (player.playing && !player.buffering && !player.ad && player.at) pos += Math.max(0, (nowMs - player.at) / 1000)
  var d = Number(player.duration) || 0
  return d > 0 ? clamp(pos, 0, d) : Math.max(0, pos)
}

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0))
  var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60
  return (h ? h + ":" + (m < 10 ? "0" : "") : "") + m + ":" + (s < 10 ? "0" : "") + s
}

function artistsText(list) {
  var out = []
  for (var i = 0; i < (list || []).length; i++) if (list[i] && list[i].name) out.push(list[i].name)
  return out.join(", ")
}

// The second line of a row.
function rowSubtitle(item) {
  if (!item) return ""
  if (item.trackId) return artistsText(item.artists) || (item.album ? item.album.name : "")
  return item.subtitle || artistsText(item.artists)
}

function nextRepeat(mode) {
  return mode === "NONE" ? "ALL" : mode === "ALL" ? "ONE" : "NONE"
}

function repeatLabel(mode) {
  return mode === "ALL" ? "Repeat all" : mode === "ONE" ? "Repeat one" : "Repeat off"
}

function nextLike(status) { return status === "LIKE" ? "INDIFFERENT" : "LIKE" }

function volumeAfter(current, steps) { return clamp(Math.round((Number(current) || 0) + steps * 5), 0, 100) }

// ------------------------------------------------------------------ lists

var GROUPS = [
  { key: "top", label: "Top result", most: 1 },
  { key: "songs", label: "Songs", most: 6 },
  { key: "albums", label: "Albums", most: 4 },
  { key: "artists", label: "Artists", most: 3 },
  { key: "playlists", label: "Playlists", most: 4 }
]

// A search result as one list: section headers and rows. With a filter,
// only that group, and all of it.
function searchRows(result, filter) {
  var rows = []
  if (!result) return rows
  for (var g = 0; g < GROUPS.length; g++) {
    var group = GROUPS[g]
    if (filter && group.key !== filter) continue
    var items = group.key === "top" ? (result.top ? [result.top] : []) : (result[group.key] || [])
    if (!filter) items = items.slice(0, group.most)
    if (items.length === 0) continue
    if (!filter) rows.push({ header: group.label, more: group.key !== "top" && (result[group.key] || []).length > group.most ? group.key : "" })
    for (var i = 0; i < items.length; i++) rows.push({ item: items[i] })
  }
  return rows
}

// Shelves of a page (artist, home, library) as one list.
function sectionRows(sections, mostPerSection) {
  var rows = []
  for (var s = 0; s < (sections || []).length; s++) {
    var sec = sections[s]
    if (!sec || !sec.items || sec.items.length === 0) continue
    if (sec.title) rows.push({ header: sec.title, more: sec.more ? sec.more.browseId : "", moreParams: sec.more ? sec.more.params : "" })
    var items = mostPerSection ? sec.items.slice(0, mostPerSection) : sec.items
    for (var i = 0; i < items.length; i++) rows.push({ item: items[i] })
  }
  return rows
}

function trackRows(tracks) {
  var rows = []
  for (var i = 0; i < (tracks || []).length; i++) rows.push({ item: tracks[i] })
  return rows
}

// The queue: what is queued, then what autoplay would pick.
function queueRows(queue) {
  var rows = []
  if (!queue) return rows
  var items = queue.items || []
  for (var i = 0; i < items.length; i++) rows.push({ item: items[i], queueIndex: i, current: i === queue.index })
  var auto = queue.automix || []
  if (auto.length) {
    rows.push({ header: "Autoplay" })
    for (var j = 0; j < auto.length; j++) rows.push({ item: auto[j], queueIndex: j, automix: true })
  }
  return rows
}

// Next row the cursor can stop on (headers are skipped).
function moveCursor(rows, index, delta) {
  if (!rows || rows.length === 0) return -1
  var i = index
  if (i < 0) i = delta > 0 ? -1 : rows.length
  for (var n = 0; n < rows.length; n++) {
    i += delta > 0 ? 1 : -1
    if (i < 0 || i >= rows.length) return index >= 0 && index < rows.length && !rows[index].header ? index : firstRow(rows)
    if (!rows[i].header) return i
  }
  return index
}

function firstRow(rows) {
  for (var i = 0; i < (rows || []).length; i++) if (!rows[i].header) return i
  return -1
}

// The line being sung (lines sorted by start, ms). -1 before the first.
function lyricIndex(lines, ms) {
  var lo = 0, hi = (lines || []).length - 1, ans = -1
  while (lo <= hi) {
    var mid = (lo + hi) >> 1
    if (lines[mid].t <= ms) { ans = mid; lo = mid + 1 } else hi = mid - 1
  }
  return ans
}

// ------------------------------------------------------------------ bridge

// Pending requests whose time is up.
function expired(pending, nowMs) {
  var out = []
  for (var id in pending) if (pending[id] && pending[id].deadline <= nowMs) out.push(Number(id))
  return out
}

// Words for the engine's state, for the one line that explains it.
function engineLine(engine, account) {
  var st = engine ? engine.status : ""
  if (st === "ready") {
    return engine.error ? errorText(engine.error) : ""
  }
  if (st === "unconfigured") return "Connect to Navidrome"
  if (st === "starting") return "Connecting to Navidrome"
  if (st === "attaching") return "Connecting"
  if (st === "stuck") return "Navidrome stopped answering. Restarting it"
  if (st === "crashed") return "Navidrome closed. Starting it again"
  if (st === "signing-in") return "Connecting to Navidrome"
  if (st === "stopped") return engine && engine.error ? errorText(engine.error) : "Wax is off"
  return "Starting"
}

function errorText(code) {
  switch (code) {
    case "auth-failed": return "Check your Navidrome username and password"
    case "server-unreachable": return "Cannot reach Navidrome. Check the server URL and connection"
    case "bad-server-url": return "Enter a valid HTTPS server URL"
    case "https-required": return "HTTPS is required. HTTP is only allowed for numeric loopback addresses (127.0.0.1 or [::1])"
    case "server-redirect": return "Use the final Navidrome URL, including its base path"
    case "invalid-response": return "The server did not return a Navidrome API response"
    case "mpv-missing": return "Install mpv to play music"
    case "mpv-redirect-support": return "Update mpv and FFmpeg. Wax needs FFmpeg 8.1 or newer to block playback redirects"
    case "playback-error": return "Could not play this track"
    case "player-closed": return "The player closed. Turn Wax on to restart it"
    case "superseded": return "A newer request took priority"
    case "queue-too-large": return "The queue can hold up to 10,000 songs"
    case "forbidden": return "Your account cannot perform that action"
    case "signin-required": return "Sign in to do that"
    case "bad-args": return "That request was not valid"
    case "timeout": return "Navidrome took too long to answer"
    case "bridge-down": return "Wax's helper is restarting"
    case "not-on-app": return "Finish signing in first"
    case "engine-signing-in": return "Finish signing in first"
    case "playing": return "That song is playing; skip it first"
    case "session-save-failed": return "Could not save the playback session"
    case "connection-save-failed": return "Could not save the Navidrome connection settings"
    case "connection-delete-failed": return "Could not remove the saved Navidrome connection"
    case "session-delete-failed": return "Signed out, but could not remove the saved queue"
    case "not-found": return "Nothing found"
    case "sleep-pause-failed": return "The sleep timer could not pause; the volume was left down"
    case "engine-busy": return "Navidrome did not close; try again"
    case "signin-failed": return "Signing in did not finish; Navidrome is still signed out"
    case "erase-refused": return "That folder is not Wax's engine profile; nothing was deleted"
    case "erase-failed": return "Some engine data could not be deleted"
    default:
      if (/^engine-/.test(code || "")) return "Navidrome is not ready yet"
      if (/^http-/.test(code || "")) return "Navidrome refused the request (" + code.slice(5) + ")"
      return "Something went wrong (" + (code || "unknown") + ")"
  }
}

// ------------------------------------------------------------------ keys

// Each key calls the service over the shell's IPC (no process of ours to
// start per press), so a failure is reported like any other user action.
var GLOBAL_KEYS = [
  { keys: "SUPER + M", mods: 64, key: "M", command: "toggle", description: "Wax Player: open or close" },
  { keys: "SUPER + ALT + M", mods: 72, key: "M", command: "playPause", description: "Wax Player: play or pause" },
  { keys: "SUPER + ALT + N", mods: 72, key: "N", command: "next", description: "Wax Player: next song" },
  { keys: "SUPER + ALT + B", mods: 72, key: "B", command: "previous", description: "Wax Player: previous song" },
  { keys: "SUPER + ALT + L", mods: 72, key: "L", command: "like", description: "Wax Player: like" }
]

// A compositor-side handle identifies the exact binding Wax registered.
// On Hyprland 0.56 even handle:remove() removes by chord. set_enabled()
// acts on the individual binding and leaves concurrent/user bindings alone.
function shortcutLua(bindsJson, shellBin, owner, revision) {
  var binds = null
  if (bindsJson !== null) {
    try { binds = JSON.parse(bindsJson) } catch (e) { return "" }
    if (!Array.isArray(binds)) return ""
  }
  var lines = [
    "local s = wax_player_shortcuts or { handles = {}, owner = 0, revision = 0 }",
    "if s.owner > " + owner + " or (s.owner == " + owner + " and s.revision >= " + revision + ") then return end",
    "wax_player_shortcuts = s; s.owner = " + owner + "; s.revision = " + revision
  ]
  if (binds === null) {
    lines.push("for _, h in pairs(s.handles) do h:set_enabled(false) end")
  } else {
    // Quote both the shell executable and the generated Lua string.
    if (!shellBin || shellBin[0] !== "/") shellBin = "/usr/share/omarchy/bin/omarchy-shell"
    var bin = "'" + shellBin.replace(/'/g, "'\\''") + "'"
    for (var i = 0; i < GLOBAL_KEYS.length; i++) {
      var k = GLOBAL_KEYS[i]
      var count = binds.filter(function (b) {
        return b && b.modmask === k.mods && String(b.key || "").toUpperCase() === k.key
      }).length
      var cmd = k.command === "toggle" ? bin + " shell toggle " + PLUGIN_ID + " '{}'" : bin + " " + PLUGIN_ID + " " + k.command
      var key = JSON.stringify(k.keys)
      lines.push("do local h = s.handles[" + key + "]",
                 "if h and h:is_enabled() ~= nil then h:set_enabled(" + (count <= 1) + ")",
                 "elseif " + (count === 0) + " then s.handles[" + key + "] = hl.bind(" + key
                   + ", hl.dsp.exec_cmd(" + JSON.stringify(cmd) + "), { description = " + JSON.stringify(k.description) + " })",
                 "end end")
    }
  }
  return lines.join("\n")
}

// ------------------------------------------------------------------ notifications

function notifyText(player) {
  if (!player || !player.title) return null
  var body = artistsText(player.artists)
  if (player.album && player.album.name) body += (body ? " — " : "") + player.album.name
  return { summary: player.title, body: body }
}

// A value stepped by ←→ inside a fixed range (SettingsView's number rows).
function stepNumber(value, delta, lo, hi) { return clamp((Number(value) || 0) + delta, lo, hi) }

// The next (or previous) item of a fixed list, wrapping (SettingsView's
// preset/option rows: eqPreset, startVolume...).
function cycleList(list, current, dir) {
  if (!list || list.length === 0) return current
  var i = list.indexOf(current)
  if (i < 0) i = 0
  i = (i + (dir > 0 ? 1 : -1) + list.length) % list.length
  return list[i]
}

// ------------------------------------------------------------------ settings

// Mirrors manifest.json's barWidget.defaults exactly (model.test.cjs checks
// the two stay in step). Settings > Advanced > "Reset settings" writes them
// over the current entry (settingsAfterReset), in one write.
var SETTINGS_DEFAULTS = {
  barControls: true, showTitle: true, maxLabelWidth: 160, showWhenIdle: true, notify: true,
  globalKeys: true, autostart: true,
  eqEnabled: false, eqPreset: "flat", eqBands: "[0,0,0,0,0,0,0,0,0,0]", eqPreamp: 0, eqLoudness: false,
  startPaused: false, startVolume: "last"
}

function settingsAfterReset(current) {
  return Object.assign({}, current || {}, SETTINGS_DEFAULTS)
}

// Settings writes go to shell.json through the shell, and come back to the
// service as the widget's whole entry, later. Writes not yet seen coming
// back (`pending`, key -> value) win over what an echo says, so a stale echo
// of an earlier write cannot undo a later one; an echo that carries a
// pending value confirms it.
function mergePendingSettings(incoming, pending) {
  var settings = Object.assign({}, incoming || {})
  var left = {}
  for (var k in pending) {
    if (JSON.stringify(settings[k]) === JSON.stringify(pending[k])) continue
    settings[k] = pending[k]
    left[k] = pending[k]
  }
  return { settings: settings, pending: left }
}


var EQ_BAND_HZ = ["32", "64", "125", "250", "500", "1k", "2k", "4k", "8k", "16k"]
var EQ_PRESETS = {
  flat: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
  bass: [6, 5, 3, 1, 0, 0, 0, 0, 0, 0],
  treble: [0, 0, 0, 0, 0, 1, 2, 3, 4, 5],
  vocal: [-2, -2, -1, 1, 3, 3, 2, 0, -1, -1],
  loudness: [4, 3, 1, 0, -1, -1, 0, 1, 3, 4]
}
var EQ_PRESET_ORDER = ["flat", "bass", "treble", "vocal", "loudness", "custom"]
var EQ_PRESET_LABELS = { flat: "Flat", bass: "Bass", treble: "Treble", vocal: "Vocal", loudness: "Loudness", custom: "Custom" }

// The bands to show for a preset: the preset's own numbers, or (for
// "custom") whatever the user last set.
function eqBandsFor(preset, customBands) {
  var p = EQ_PRESETS[preset]
  if (p) return p.slice()
  return Array.isArray(customBands) && customBands.length === 10 ? customBands.slice() : EQ_PRESETS.flat.slice()
}

// eqBands is stored as a JSON string (the manifest schema has no array
// type); this is always a 10-number array, whatever is in the setting.
function parseEqBands(json) {
  try {
    var v = JSON.parse(json)
    if (Array.isArray(v) && v.length === 10) return v.map(function (n) { return clamp(Number(n) || 0, -12, 12) })
  } catch (e) { /* fall through */ }
  return EQ_PRESETS.flat.slice()
}

function eqBandDb(bands, index) { return clamp(Number((bands || [])[index]) || 0, -12, 12) }

// The eq.set payload actually sent to the page. Off (eqEnabled false) always
// means flat gains, no preamp and no loudness, whatever preset or custom
// bands are stored — they stay untouched in settings, so turning it back on
// returns exactly what was there before.
function eqPayload(enabled, preset, customBands, preamp, loudness) {
  if (!enabled) return { preset: "flat", bands: EQ_PRESETS.flat.slice(), preamp: 0, loudness: false }
  return { preset: preset, bands: eqBandsFor(preset, customBands), preamp: clamp(Number(preamp) || 0, -12, 0), loudness: !!loudness }
}

// ------------------------------------------------------------------ sleep timer (Playback; not persisted)

var SLEEP_OPTIONS = ["off", "15", "30", "60", "end"]
function sleepLabel(mode) {
  switch (mode) {
    case "15": return "15 min"
    case "30": return "30 min"
    case "60": return "60 min"
    case "end": return "End of song"
    default: return "Off"
  }
}
function nextSleepOption(mode, dir) {
  var i = SLEEP_OPTIONS.indexOf(mode)
  if (i < 0) i = 0
  i = (i + (dir > 0 ? 1 : -1) + SLEEP_OPTIONS.length) % SLEEP_OPTIONS.length
  return SLEEP_OPTIONS[i]
}
// Milliseconds until the 10 s fade should start for a plain countdown
// timer, or -1 for "off" and "end" (which have no fixed delay).
function sleepFadeDelayMs(mode) {
  var minutes = { "15": 15, "30": 30, "60": 60 }[mode]
  return minutes ? Math.max(0, minutes * 60000 - 10000) : -1
}
// "End of song": true the instant the fade should start — the armed song is
// still the one playing and is within its last 10 s of its own duration.
// False once a fade is already running (one-shot) or a different song is
// playing (skipped away from, or it already changed): whatever comes after
// the armed song never fires a fade of its own.
function shouldStartSleepFade(mode, armedVideoId, trackId, duration, position, alreadyFading) {
  if (mode !== "end" || !armedVideoId || alreadyFading) return false
  if (trackId !== armedVideoId) return false
  return duration > 0 && (duration - position) <= 10
}

// The fade: `steps` volume levels from the current volume down to 0, evenly
// spaced (Service.qml calls setVolume with each, one per tick).
function fadeVolumeSteps(fromVolume, steps) {
  steps = Math.max(1, Math.floor(steps) || 1)
  var out = []
  for (var i = 1; i <= steps; i++) out.push(Math.max(0, Math.round(fromVolume * (1 - i / steps))))
  return out
}

// The volume a fade had started from, to give back when the fade is cut
// short (the timer turned off or changed mid-fade); null when none runs.
function sleepVolumeToRestore(fadeVolume) {
  return fadeVolume >= 0 ? fadeVolume : null
}
// After the fade's pause, looked at a moment later: "restore" the volume
// once the song really is paused; "retry" the pause once if it is still
// playing; then "give-up" and stay faded down (a sleeper is not woken by
// the song coming back at full volume).
function sleepAfterPause(playing, tries) {
  if (!playing) return "restore"
  return tries < 1 ? "retry" : "give-up"
}

// startVolume: "last" (do nothing) or a 0-100 percent to apply once, after
// the engine's own restore has run. null means "leave it".
function startVolumeFor(setting) {
  if (setting === undefined || setting === null || setting === "last" || setting === "") return null
  var n = Number(setting)
  return isFinite(n) ? clamp(Math.round(n), 0, 100) : null
}

// ------------------------------------------------------------------ key hints

// Every panel key, for the "?" list.
var ALL_KEY_HINTS = [
  ["space", "play or pause"], ["n / p", "next / previous"], [", / .", "back / forward 10 s"], ["- / =", "volume"],
  ["m", "mute"], ["f", "like / unlike"], ["r", "repeat"], ["s", "shuffle"], ["1-4 or ← →", "tabs"], ["/", "search"],
  ["↵", "play or open"], ["e / a", "play next / add to queue"], ["R", "radio"], ["g / o", "artist / album"],
  ["x, J / K", "remove, move (queue)"], ["[ ]", "filter / section"], ["i", "connection settings"], ["esc", "back / close"],
  ["?", "show or hide this list"]
]

// The footer line: the view's main key, then play, next and like (when
// there is a song to like). Four at most; "?" sits apart, at the right.
// While a text field has the keys, letters and space type into it: only
// the field's own keys are shown.
function footerHints(viewHints, canLike, inField) {
  if (inField) return Array.isArray(viewHints) ? viewHints.slice(0, 4) : []
  var out = []
  var first = Array.isArray(viewHints) && viewHints.length ? viewHints[0] : null
  var common = [["space", "play/pause"], ["n p", "next/previous"]]
  if (canLike) common.push(["f", "like"])
  if (first && !common.some(function (h) { return h[0] === first[0] })) out.push(first)
  return out.concat(common).slice(0, 4)
}
