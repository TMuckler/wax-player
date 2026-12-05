"""Wax's private JSON-lines service: API, playback, queue and persistence."""
import asyncio
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import random
import signal
import time
import urllib.parse

from .navidrome import REQUEST_LIMIT, Client, Error, credentials, private_json, text, trim_cache
from .player import Player

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "local.wax.player"
VERSION = json.loads((ROOT / "manifest.json").read_text())["version"]
MAX_QUEUE = 10000
IMPORT_OPS = ("play", "radio", "queue.add")


def number(value, low, high, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise Error("bad-args")
    if integer and int(value) != value:
        raise Error("bad-args")
    return int(value) if integer else value


def boolean(value):
    if not isinstance(value, bool):
        raise Error("bad-args")
    return value


def choice(value, values):
    if value not in values:
        raise Error("bad-args")
    return value


class Bridge:
    def __init__(self, runtime=None, config=None, state=None, cache=None, player_factory=Player):
        home = Path.home()
        self.runtime = Path(runtime or os.environ.get("WAX_RUNTIME_DIR") or Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / PLUGIN_ID)
        self.config_path = Path(config or Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / PLUGIN_ID / "connection.json")
        self.state_path = Path(state or Path(os.environ.get("XDG_STATE_HOME", home / ".local/state")) / PLUGIN_ID / "session.json")
        self.cache = Path(cache or Path(os.environ.get("XDG_CACHE_HOME", home / ".cache")) / PLUGIN_ID)
        self.request_slots = asyncio.Semaphore(REQUEST_LIMIT)
        self.api = None
        self.account = {"signedIn": False, "url": "", "username": ""}
        self.status = "stopped"
        self.error = ""
        self.want_running = not bool(os.environ.get("WAX_NO_LAUNCH"))
        self.stop_during_start = False
        self.start_paused = os.environ.get("WAX_START_PAUSED") == "1"
        self.start_volume = None
        raw_volume = os.environ.get("WAX_START_VOLUME", "")
        if raw_volume.isdigit():
            self.start_volume = max(0, min(100, int(raw_volume)))
        self.player = player_factory(self.player_event)
        self.items = []
        self.index = -1
        self.position = 0
        self.duration = 0
        self.volume = 75
        self.muted = False
        self.repeat = "NONE"
        self.playing = False
        self.buffering = False
        self.loaded = False
        self.load_task = None
        # mpv can become idle at EOF before the next queue decision runs.
        self.requested_pause = False
        self.queue_version = 0
        self.epoch = 0
        self.eq = {"bands": [0] * 10, "preamp": 0, "loudness": False}
        self.clients = set()
        self.ui = set()
        self.ui_last = time.monotonic()
        self.lock = asyncio.Lock()
        self.library_lock = asyncio.Lock()
        self.import_lock = asyncio.Lock()
        self.connection_request = 0
        self.engine_generation = 0
        self.play_intent = 0
        self.selection_task = None
        self.done = asyncio.Event()
        self.tasks = set()
        self.mpris = None
        self.listened = 0
        self.listen_at = time.monotonic()
        self.scrobbled = False
        self.saved_at = 0
        self.resume_playing = False
        try:
            config_data = json.loads(self.config_path.read_text())
            self.api = Client(config_data, self.cache, self.request_slots)
            self.account.update(url=self.api.config["url"], username=self.api.config["username"])
            saved = json.loads(self.state_path.read_text())
            identity = self.api.config["url"] + "\0" + self.api.config["username"]
            if isinstance(saved, dict) and saved.get("identity") == identity:
                items = saved.get("items", [])
                if not isinstance(items, list):
                    raise Error("bad-session")
                items = items[:MAX_QUEUE]
                for item in items:
                    if not isinstance(item, dict):
                        raise Error("bad-session")
                    text(item.get("trackId"))
                    number(item.get("duration", 0), 0, 864000)
                    for key in ("title", "thumb", "coverId"):
                        if not isinstance(item.get(key, ""), str):
                            raise Error("bad-session")
                    artists, album = item.get("artists", []), item.get("album", {})
                    if not isinstance(artists, list) or any(not isinstance(a, dict) or not isinstance(a.get("name"), str) for a in artists):
                        raise Error("bad-session")
                    if not isinstance(album, dict) or not isinstance(album.get("name", ""), str):
                        raise Error("bad-session")
                index = number(saved.get("index", -1), -1, max(-1, len(items) - 1), True)
                position = number(saved.get("position", 0), 0, 864000)
                volume = number(saved.get("volume", 75), 0, 100)
                muted = boolean(saved.get("muted", False))
                repeat = choice(saved.get("repeat", "NONE"), ("NONE", "ALL", "ONE"))
                playing = boolean(saved.get("playing", False))
                # Adopt a session only after all fields have passed validation.
                self.items, self.index, self.position = items, index, position
                self.volume, self.muted, self.repeat = volume, muted, repeat
                self.resume_playing = playing
        except (OSError, ValueError, KeyError, TypeError, Error):
            pass

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    @property
    def current(self):
        return self.items[self.index] if 0 <= self.index < len(self.items) else {}

    @property
    def wants_playback(self):
        return not self.requested_pause if self.load_task else self.playing

    def snapshot(self):
        playing = self.wants_playback
        return dict(self.current, position=self.position, duration=self.duration or self.current.get("duration", 0),
                    playing=playing, playbackStatus="Playing" if playing else "Paused" if self.loaded or self.load_task else "Stopped",
                    buffering=self.buffering, volume=self.volume, muted=self.muted,
                    repeat=self.repeat, at=int(time.time() * 1000))

    def engine(self):
        return {"status": self.status, "error": self.error, "wantRunning": self.want_running,
                "signedIn": self.account["signedIn"], "backend": "navidrome", "mpris": bool(self.mpris and self.mpris.available)}

    def hello(self):
        return {"version": VERSION, "launchKey": os.environ.get("WAX_LAUNCH_KEY", ""), "engine": self.engine(),
                "account": self.account, "player": self.snapshot(), "queueVersion": self.queue_version}

    def write(self, writer, msg):
        if writer.is_closing():
            return
        if writer.transport.get_write_buffer_size() > 2 << 20:
            writer.close()
            return
        writer.write((json.dumps(msg, separators=(",", ":")) + "\n").encode())

    def emit(self, event, data):
        for writer in tuple(self.clients):
            self.write(writer, {"event": event, "data": data})
        if event == "player" and self.mpris:
            self.mpris.update(data)

    def publish(self):
        self.emit("player", self.snapshot())

    def changed_queue(self):
        self.queue_version += 1
        self.emit("queue", {"version": self.queue_version})
        self.save()
        self.publish()

    def save(self):
        if not self.api:
            return
        playing = self.wants_playback if self.status == "ready" else self.resume_playing
        try:
            private_json(self.state_path, {"identity": self.api.config["url"] + "\0" + self.api.config["username"],
                         "items": self.items, "index": self.index, "position": self.position, "playing": playing,
                         "volume": self.volume, "muted": self.muted, "repeat": self.repeat})
        except OSError:
            # A full/unavailable state directory must not stop IPC or audio.
            if not self.error:
                self.error = "session-save-failed"
                self.emit("engine", self.engine())
        else:
            if self.error == "session-save-failed":
                self.error = ""
                self.emit("engine", self.engine())
        self.saved_at = time.monotonic()

    def player_event(self, event):
        now = time.monotonic()
        if self.playing and not self.buffering:
            self.listened += max(0, min(5, now - self.listen_at))
        self.listen_at = now
        if event["event"] == "property-change":
            name, value = event.get("name"), event.get("data")
            if value is None:
                return
            if name in ("time-pos", "duration", "paused-for-cache") and not self.loaded:
                return
            if name == "time-pos":
                self.position = max(0, value)
            elif name == "duration":
                self.duration = max(0, value)
            elif name == "pause":
                self.playing = not value and self.loaded
            elif name == "volume":
                self.volume = value
            elif name == "mute":
                self.muted = value
            elif name == "paused-for-cache":
                self.buffering = value
            elif name == "idle-active" and value:
                self.playing = False
            threshold = min(240, self.duration / 2) if self.duration > 0 else 240
            if self.current and self.listened >= threshold and not self.scrobbled:
                self.scrobbled = True
                self.spawn(self.scrobble(self.api, self.current["trackId"], True))
            self.publish()
            if now - self.saved_at > 10:
                self.save()
        elif event["event"] == "end-file":
            if event.get("reason") == "eof" and self.loaded:
                self.spawn(self.finished(self.epoch))
            elif event.get("reason") == "error" and self.loaded:
                self.playing = self.loaded = self.buffering = False
                self.error = "playback-error"
                self.emit("engine", self.engine())
                self.publish()
        elif event["event"] == "disconnected":
            self.engine_generation += 1
            self.epoch += 1
            self.cancel_load("player-closed")
            if self.selection_task is not None:
                self.selection_task.cancel("player-closed")
            self.playing = self.loaded = self.buffering = self.resume_playing = False
            self.status = "stopped"
            self.want_running = False
            self.error = "player-closed"
            self.save()
            self.emit("engine", self.engine())
            self.publish()

    async def scrobble(self, api, ident, submission):
        if api:
            with contextlib.suppress(Error):
                await api.request("scrobble", id=ident, submission="true" if submission else "false")

    async def finished(self, epoch):
        try:
            async with self.playback_change():
                if epoch != self.epoch or not self.loaded:
                    return
                if self.repeat == "ONE":
                    self.begin_load(self.index, paused=self.requested_pause)
                else:
                    await self.advance(1, eof=True)
        except Error as e:
            if e.code != "superseded" and epoch == self.epoch:
                self.error = e.code
                self.playing = False
                self.emit("engine", self.engine())
                self.publish()

    @contextlib.asynccontextmanager
    async def playback_change(self):
        # Serialize the queue decision, then acknowledge its stream load outside
        # the lock. Commands that didn't start a load needn't wait for one.
        async with self.lock:
            previous = self.load_task
            yield
            pending = self.load_task
        if pending is not None and pending is not previous:
            await self.wait_playback_task(pending)

    async def wait_playback_task(self, task):
        try:
            return await task
        except asyncio.CancelledError as e:
            if asyncio.current_task().cancelling():
                raise
            raise Error("player-closed" if e.args == ("player-closed",) else "superseded") from None

    async def start(self, restart=False):
        async with self.lock:
            if restart:
                await self.stop()
            if self.status in ("ready", "starting"):
                return self.engine()
            self.want_running = True
            self.error = ""
            api = self.api
            generation = self.engine_generation
            self.stop_during_start = False
            self.status = "starting" if api else "unconfigured"
            self.emit("engine", self.engine())
            if not api:
                return self.engine()

        try:
            await api.request("ping")
        except Error as e:
            if generation == self.engine_generation:
                self.start_failed(e)
            raise
        async with self.playback_change():
            if generation != self.engine_generation or self.done.is_set():
                raise Error("superseded")
            await self.start_player(restore=not self.stop_during_start)
        return self.engine()

    def start_failed(self, error):
        self.error = error.code
        self.status = "stopped"
        self.want_running = False
        self.loaded = self.playing = self.buffering = False
        if error.code == "auth-failed":
            self.account["signedIn"] = False
        self.publish()
        self.emit("account", self.account)
        self.emit("engine", self.engine())

    async def start_player(self, *, restore=True):
        self.want_running = True
        self.error = ""
        self.account["signedIn"] = True
        try:
            volume, muted = self.start_volume if self.start_volume is not None else self.volume, self.muted
            await self.player.start(direct_http=self.api.direct_http)
            self.status = "ready"
            await self.player.command("set_property", "volume", volume)
            await self.player.command("set_property", "mute", muted)
            await self.apply_eq(self.eq)
            if restore and self.current and not self.loaded:
                self.begin_load(self.index, paused=self.start_paused or not self.resume_playing, position=self.position)
        except Error as e:
            with contextlib.suppress(Error):
                await self.player.stop()
            self.start_failed(e)
            raise
        self.emit("account", self.account)
        self.emit("engine", self.engine())

    async def stop(self):
        self.engine_generation += 1
        if self.status == "ready":
            self.resume_playing = self.wants_playback
        self.save()
        self.cancel_load()
        self.epoch += 1
        await self.player.stop()
        self.loaded = self.playing = self.buffering = False
        self.want_running = False
        self.status = "stopped"
        self.emit("engine", self.engine())
        self.publish()

    async def ensure_cover(self, api, track):
        thumb = track.get("thumb", "")
        if thumb and not thumb.startswith("file:"):
            return
        try:
            if thumb and Path(urllib.parse.unquote(urllib.parse.urlsplit(thumb).path)).is_file():
                return
            track["thumb"] = await api.cover(track.get("coverId"))
        except (OSError, ValueError):
            track["thumb"] = ""

    def cancel_load(self, reason="superseded"):
        if self.load_task is not None:
            self.load_task.cancel(reason)
            self.load_task = None

    def begin_load(self, index, paused=False, position=0, *, cover_checked=False):
        index = number(index, 0, len(self.items) - 1, True)
        if self.status != "ready":
            raise Error("engine-stopped")
        self.cancel_load()
        self.epoch += 1
        self.index = index
        self.loaded = False
        self.playing = False
        self.position = position
        self.duration = self.current.get("duration", 0)
        self.listened = 0
        self.scrobbled = False
        self.listen_at = time.monotonic()
        self.requested_pause = paused
        self.buffering = True
        self.load_task = self.spawn(self.open_stream(self.api, self.current, position, cover_checked))
        self.changed_queue()
        return self.load_task

    def check_current_load(self):
        if self.load_task is not asyncio.current_task():
            raise Error("superseded")

    async def open_stream(self, api, track, position, cover_checked):
        try:
            if not cover_checked:
                # Release the previous file before waiting for the new track's art.
                await self.player.command("stop")
                self.check_current_load()
                await self.ensure_cover(api, track)
                self.check_current_load()
            await self.player.command("set_property", "pause", self.requested_pause)
            self.check_current_load()
            # Per-file start option avoids racing a seek against file-loaded.
            await self.player.load(api.url("stream", id=track["trackId"]), position)
            self.check_current_load()
        except Exception as e:
            # Restore a consistent transport state for every failed load.
            self.check_current_load()
            # A rejected loadfile command can leave the previous song playing.
            with contextlib.suppress(Error, OSError):
                await self.player.command("stop")
            self.check_current_load()
            self.loaded = self.playing = self.buffering = False
            self.error = e.code if isinstance(e, Error) else "playback-error"
            self.load_task = None
            self.changed_queue()
            self.emit("engine", self.engine())
            raise Error(self.error) from None
        finally:
            if self.load_task is asyncio.current_task():
                self.load_task = None
        self.loaded = True
        self.buffering = False
        self.playing = not self.requested_pause
        self.error = ""
        self.changed_queue()
        self.spawn(self.scrobble(api, track["trackId"], False))

    async def advance(self, direction, eof=False):
        if not self.items:
            return
        if direction < 0 and self.position > 5 and not eof:
            if self.loaded:
                await self.player.command("seek", 0, "absolute+exact")
            else:
                self.begin_load(self.index, paused=not self.wants_playback)
            return
        index = self.index + direction
        if self.repeat == "ALL":
            index %= len(self.items)
        if not 0 <= index < len(self.items):
            if direction < 0:
                index = 0
            else:
                self.cancel_load()
                self.playing = self.loaded = self.buffering = False
                await self.player.command("stop")
                self.save()
                self.publish()
                return
        self.begin_load(index, paused=self.requested_pause if eof else not self.wants_playback)

    async def apply_eq(self, args):
        bands = args.get("bands")
        if not isinstance(bands, list) or len(bands) != 10:
            raise Error("bad-args")
        bands = [number(v, -12, 12) for v in bands]
        preamp = number(args.get("preamp", 0), -12, 0)
        loudness = boolean(args.get("loudness", False))
        self.eq = {"bands": bands, "preamp": preamp, "loudness": loudness}
        filters = []
        if preamp:
            filters.append(f"volume={preamp}dB")
        for frequency, gain in zip((32, 64, 125, 250, 500, 1000, 2000, 4000, 8000, 16000), bands):
            if gain:
                filters.append(f"equalizer=f={frequency}:t=o:w=1:g={gain}")
        if loudness:
            filters.append("acompressor=threshold=0.125:ratio=3:attack=20:release=250:makeup=2")
        if self.status == "ready":
            await self.player.command("set_property", "af", "lavfi=[" + ",".join(filters) + "]" if filters else "")
        return {"applied": True}

    async def dispatch(self, op, args, *, pending_imports=None):
        if not isinstance(op, str) or not isinstance(args, dict):
            raise Error("bad-args")
        if op == "app.quit":
            self.emit("quit", {})
            self.done.set()
            return {"done": True}
        # Queries may run concurrently with transport, so an API request cannot stall pause.
        if op == "hello":
            return self.hello()
        if op == "state":
            return {"player": self.snapshot(), "account": self.account, "queueVersion": self.queue_version}
        if op == "queue":
            return {"items": self.items, "index": self.index, "automix": []}
        if op == "account.info":
            return dict(self.account, name=self.account.get("username", ""), email="", avatar="")
        if op == "engine.version":
            return {"product": "mpv / Navidrome", "version": VERSION}
        if op == "art":
            if not self.api:
                raise Error("signin-required")
            uri = await self.api.cover(text(args.get("coverId")))
            return {"path": urllib.parse.unquote(urllib.parse.urlsplit(uri).path), "uri": uri}
        if op in ("search", "browse", "home", "library", "lyrics", "suggest"):
            api = self.api
            if not api or not self.account["signedIn"]:
                raise Error("signin-required")
            if op == "search":
                offset = args.get("continuation", "0") or "0"
                if not isinstance(offset, str) or not offset.isdecimal() or len(offset) > 7:
                    raise Error("bad-args")
                group = choice(args.get("filter", ""), ("", "songs", "albums", "artists", "playlists"))
                return await api.search(text(args.get("q"), 200), group, int(offset))
            if op == "browse":
                offset = args.get("continuation", "0") or "0"
                if not isinstance(offset, str) or not offset.isdecimal() or len(offset) > 7:
                    raise Error("bad-args")
                return await api.browse(text(args.get("id")), int(offset))
            if op == "home":
                return await api.home()
            if op == "library":
                return await api.library(args.get("section"))
            if op == "lyrics":
                return await api.lyrics(text(args.get("trackId")))
            return {"suggestions": []}
        if op in ("play", "radio", "transport", "queue.jump"):
            self.play_intent += 1
            if self.selection_task is not None:
                self.selection_task.cancel()
        if op == "connection.save":
            return await self.connect(args)
        if op == "seek":
            return await self.seek(args)
        if op in ("engine.start", "engine.restart"):
            return await self.start(restart=op == "engine.restart")
        if op in IMPORT_OPS:
            return await self.import_tracks(op, args, pending_imports)
        if op in ("like", "playlist.create", "playlist.add"):
            async with self.library_lock:
                return await self.library_mutate(op, args)
        async with self.playback_change():
            return await self.mutate(op, args)

    async def seek(self, args):
        value = number(args.get("seconds"), 0, 864000)
        epoch = self.epoch
        # A desktop SetPosition names a specific playback occurrence.
        if args.get("epoch", epoch) != epoch:
            return {"done": True}
        if self.load_task is not None:
            # Other controls can supersede the load while the seek waits for its file.
            await self.wait_playback_task(asyncio.shield(self.load_task))
        async with self.lock:
            if epoch != self.epoch:
                if "epoch" in args:
                    return {"done": True}
                raise Error("superseded")
            self.ready_api()
            value = min(value, self.duration) if self.duration else value
            await self.player.command("seek", value, "absolute+exact")
            if self.mpris:
                self.mpris.seeked(value)
            return {"done": True}

    def ready_api(self):
        if not self.api or not self.account["signedIn"]:
            raise Error("signin-required")
        if self.status != "ready":
            raise Error("engine-stopped")
        return self.api

    async def fetch_import(self, api, op, args):
        if op == "radio":
            ident = text(args.get("trackId"))
            seed = await api.song(ident)
            try:
                rows = (await api.request("getSimilarSongs2", id=ident, count=50)).get("similarSongs2", {}).get("song", [])
            except Error as e:
                if e.code not in ("api-error", "not-found"):
                    raise
                rows = []
            if not rows:
                rows = (await api.request("getRandomSongs", size=50)).get("randomSongs", {}).get("song", [])
            tracks = [seed] + await api.items([r for r in rows if r["id"] != ident], art=False)
        elif op == "play":
            if args.get("playlistId"):
                tracks = await api.playlist_tracks(text(args["playlistId"]))
            else:
                tracks = [await api.song(text(args.get("trackId")))]
        elif "playlistId" in args:
            collection = text(args["playlistId"])
            if "trackIds" in args or not collection.startswith(("album:", "playlist:")):
                raise Error("bad-args")
            tracks = await api.playlist_tracks(collection)
        else:
            ids = args.get("trackIds")
            if not isinstance(ids, list) or not 1 <= len(ids) <= 50:
                raise Error("bad-args")
            tracks = [await api.song(text(i)) for i in ids]
        if not tracks:
            raise Error("not-found")
        if len(tracks) > MAX_QUEUE:
            raise Error("queue-too-large")
        return tracks

    async def prepare_selection(self, api, op, args):
        tracks = await self.fetch_import(api, op, args)
        if boolean(args.get("shuffle", False)):
            random.shuffle(tracks)
        ident = args.get("trackId")
        index = next((i for i, track in enumerate(tracks) if track["trackId"] == ident), 0)
        await self.ensure_cover(api, tracks[index])
        return tracks, index

    async def import_tracks(self, op, args, pending_imports):
        api = self.ready_api()
        generation = self.engine_generation
        intent = self.play_intent
        play = op != "queue.add"
        play_next = not play and boolean(args.get("next", False))
        deadline = args.get("deadlineMs")
        if deadline is not None:
            deadline = number(deadline, 0, 2**53 - 1) / 1000
        try:
            async with asyncio.timeout(None if deadline is None else deadline - time.time()), self.import_lock:
                if play:
                    if intent != self.play_intent:
                        raise Error("superseded")
                    self.selection_task = self.spawn(self.prepare_selection(api, op, args))
                    try:
                        tracks, index = await self.wait_playback_task(self.selection_task)
                    finally:
                        self.selection_task = None
                else:
                    tracks = await self.fetch_import(api, op, args)

                async with self.lock:
                    if deadline is not None and time.time() >= deadline:
                        raise Error("timeout")
                    if api is not self.api:
                        raise Error("account-changed")
                    if generation != self.engine_generation or self.done.is_set():
                        raise Error("engine-stopped")
                    self.ready_api()
                    if play:
                        if intent != self.play_intent:
                            raise Error("superseded")
                        if pending_imports is not None:
                            pending_imports.discard(asyncio.current_task())
                        self.items = tracks
                        pending = self.begin_load(index, cover_checked=True)
                    else:
                        if len(self.items) + len(tracks) > MAX_QUEUE:
                            raise Error("queue-too-large")
                        at = self.index + 1 if play_next else len(self.items)
                        self.items[at:at] = tracks
                        self.changed_queue()
                        return {"done": True}
            await self.wait_playback_task(pending)
            return {"done": True}
        except TimeoutError:
            raise Error("timeout") from None

    async def library_mutate(self, op, args):
        api = self.api
        if not api or not self.account["signedIn"]:
            raise Error("signin-required")
        if op == "like":
            ident = text(args.get("trackId"))
            status = choice(args.get("status"), ("LIKE", "INDIFFERENT"))
            await api.request("star" if status == "LIKE" else "unstar", id=ident)
            if api is not self.api:
                raise Error("account-changed")
            for item in self.items:
                if item["trackId"] == ident:
                    item["like"] = status
            self.changed_queue()
            if api is self.api:
                self.emit("library", {})
            return {"like": status}
        if op == "playlist.create":
            ids = args.get("trackIds", [])
            if not isinstance(ids, list) or len(ids) > MAX_QUEUE:
                raise Error("bad-args")
            result = await api.request("createPlaylist", name=text(args.get("title"), 150), songId=[text(i) for i in ids])
            if api is self.api:
                self.emit("library", {})
            return {"playlistId": "playlist:" + result["playlist"]["id"]}
        if op == "playlist.add":
            ident = text(args.get("playlistId"))
            if not ident.startswith("playlist:"):
                raise Error("bad-args")
            await api.request("updatePlaylist", playlistId=ident.split(":", 1)[1], songIdToAdd=text(args.get("trackId")))
            if api is self.api:
                self.emit("library", {})
            return {"added": True}

    async def connect(self, args):
        self.connection_request += 1
        request = self.connection_request
        generation = self.engine_generation
        if not args.get("password") and self.api and args.get("url", "").rstrip("/") == self.api.config["url"] and args.get("username") == self.api.config["username"]:
            config = self.api.config
        else:
            config = credentials(args.get("url"), args.get("username"), args.get("password"))
        api = Client(config, self.cache, self.request_slots)
        await api.request("ping")  # Failed sign-in leaves the old account intact.
        async with self.playback_change():
            if request != self.connection_request or generation != self.engine_generation or self.done.is_set():
                raise Error("superseded")
            changed = not self.api or (self.api.config["url"], self.api.config["username"]) != (config["url"], config["username"])
            try:
                private_json(self.config_path, config)
            except OSError:
                raise Error("connection-save-failed") from None
            await self.stop()
            self.api = api
            if changed:
                self.items, self.index, self.position = [], -1, 0
                self.duration = 0
                self.resume_playing = False
            self.account = {"signedIn": True, "url": config["url"], "username": config["username"]}
            self.changed_queue()
            await self.start_player()
            return {"connected": True}

    async def mutate(self, op, args):
        if op == "signout":
            try:
                self.config_path.unlink(missing_ok=True)
            except OSError:
                raise Error("connection-delete-failed") from None
            await self.stop()
            self.api = None
            self.items, self.index, self.position = [], -1, 0
            self.duration = 0
            self.resume_playing = False
            self.account = {"signedIn": False, "url": "", "username": ""}
            self.status = "unconfigured"
            self.error = ""
            self.emit("account", self.account)
            self.emit("engine", self.engine())
            self.changed_queue()
            try:
                self.state_path.unlink(missing_ok=True)
            except OSError:
                raise Error("session-delete-failed") from None
            return {"done": True}
        if op == "engine.stop":
            await self.stop()
            return self.engine()
        if op == "bridge.quit":
            self.done.set()
            return {"done": True}
        if op == "start.set":
            self.start_paused = boolean(args.get("paused", False))
            self.start_volume = None if args.get("volume") is None else number(args["volume"], 0, 100)
            return {"done": True}
        if op == "eq.set":
            return await self.apply_eq(args)
        if op == "cache.clear":
            try:
                trim_cache(self.cache, keep=0)
            except OSError:
                raise Error("cache-clear-failed") from None
            return {"done": True}
        if self.status == "starting" and op == "transport" and args.get("action") in ("pause", "stop"):
            self.resume_playing = False
            if args["action"] == "stop":
                self.stop_during_start = True
                self.position = 0
            self.save()
            self.publish()
            return {"done": True}
        self.ready_api()
        if op == "transport":
            action = choice(args.get("action"), ("play", "pause", "toggle", "next", "previous", "stop"))
            if action == "stop":
                self.cancel_load()
                self.playing = self.loaded = self.buffering = False
                self.position = 0
                self.epoch += 1
                await self.player.command("stop")
                self.save()
                self.publish()
            elif self.index < 0 and self.items and action in ("play", "toggle"):
                self.begin_load(0)
            elif action in ("next", "previous"):
                await self.advance(1 if action == "next" else -1)
            elif self.current:
                if self.loaded or self.load_task:
                    paused = action == "pause" or (action == "toggle" and not self.requested_pause)
                    self.requested_pause = paused
                    await self.player.command("set_property", "pause", paused)
                    self.playing = self.loaded and not paused
                    self.save()
                    self.publish()
                elif action != "pause":
                    self.begin_load(self.index)
            return {"done": True}
        if op == "volume":
            value = number(args.get("level"), 0, 100)
            await self.player.command("set_property", "volume", value)
            if value > 0:
                await self.player.command("set_property", "mute", False)
            return {"done": True}
        if op == "mute":
            await self.player.command("set_property", "mute", boolean(args.get("muted")))
            return {"done": True}
        if op == "repeat":
            self.repeat = choice(args.get("mode"), ("NONE", "ALL", "ONE"))
        elif op == "shuffle":
            # Keep the current occurrence and already-played prefix stable.
            tail = self.items[self.index + 1:]
            random.shuffle(tail)
            self.items[self.index + 1:] = tail
        elif op == "queue.move":
            source = number(args.get("from"), 0, len(self.items) - 1, True)
            target = number(args.get("to"), 0, len(self.items) - 1, True)
            item = self.items.pop(source)
            self.items.insert(target, item)
            if self.index == source:
                self.index = target
            elif source < self.index <= target:
                self.index -= 1
            elif target <= self.index < source:
                self.index += 1
        elif op in ("queue.remove", "queue.jump"):
            index = number(args.get("index"), 0, len(self.items) - 1, True)
            if op == "queue.jump":
                self.begin_load(index)
                return {"done": True}
            if index == self.index:
                raise Error("playing")
            self.items.pop(index)
            if index < self.index:
                self.index -= 1
        else:
            raise Error("bad-args")
        self.changed_queue()
        return {"done": True}

    async def client(self, reader, writer):
        self.clients.add(writer)
        for name, data in (("engine", self.engine()), ("account", self.account), ("player", self.snapshot())):
            self.write(writer, {"event": name, "data": data})
        requests = set()
        imports = set()
        async def handle(req):
            ident = req.get("id") if isinstance(req, dict) else None
            try:
                if type(ident) is not int:
                    raise Error("bad-args")
                if self.done.is_set():
                    raise Error("engine-stopped")
                if req.get("op") == "ui.attach":
                    self.ui.add(writer)
                    result = {"attached": True}
                elif req.get("op") in IMPORT_OPS:
                    result = await self.dispatch(req["op"], req.get("args", {}), pending_imports=imports)
                else:
                    result = await self.dispatch(req.get("op"), req.get("args", {}))
                self.write(writer, {"id": ident, "ok": True, "data": result})
            except Error as e:
                self.write(writer, {"id": ident, "ok": False, "error": e.code})
            except (KeyError, ValueError, TypeError):
                self.write(writer, {"id": ident, "ok": False, "error": "bad-args"})
            except Exception:
                # Never log request arguments or URLs: they may carry credentials.
                self.write(writer, {"id": ident, "ok": False, "error": "internal-error"})
        try:
            while line := await reader.readline():
                if len(requests) >= 32:
                    break
                try:
                    req = json.loads(line)
                except ValueError:
                    self.write(writer, {"id": None, "ok": False, "error": "bad-json"})
                    continue
                task = self.spawn(handle(req))
                if isinstance(req, dict) and req.get("op") in IMPORT_OPS:
                    imports.add(task)
                    task.add_done_callback(imports.discard)
                requests.add(task)
                task.add_done_callback(requests.discard)
        except (OSError, ValueError):
            pass
        finally:
            for task in imports:
                task.cancel()
            # Buffered requests may attach the UI after EOF was already read.
            # Finish them before removing the connection from the lease set.
            try:
                await asyncio.gather(*requests, return_exceptions=True)
            finally:
                self.clients.discard(writer)
                if writer in self.ui:
                    self.ui.remove(writer)
                    self.ui_last = time.monotonic()
                writer.close()

    async def lease(self):
        seconds = float(os.environ.get("WAX_ORPHAN_SECONDS", "0"))
        while not self.done.is_set():
            await asyncio.sleep(5)
            if seconds > 0 and not self.ui and time.monotonic() - self.ui_last > seconds:
                self.done.set()
            # Bound artwork cache without deleting connection or library data.
            with contextlib.suppress(OSError):
                trim_cache(self.cache, keep=1000)

    async def restore_session(self):
        with contextlib.suppress(Error):
            await self.start()

    async def run(self):
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.runtime.chmod(0o700)
        with (self.runtime / "bridge.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            path = self.runtime / "bridge.sock"
            path.unlink(missing_ok=True)
            server = await asyncio.start_unix_server(self.client, path=path, limit=1 << 20)
            path.chmod(0o600)
            from .mpris import Mpris
            self.mpris = Mpris(self)
            self.mpris.start()
            for sig in (signal.SIGINT, signal.SIGTERM):
                asyncio.get_running_loop().add_signal_handler(sig, self.done.set)
            lease = self.spawn(self.lease())
            try:
                if self.want_running:
                    self.spawn(self.restore_session())
                await self.done.wait()
            finally:
                server.close()
                # Cancel requests before stopping mpv: an in-flight start or
                # connection change must not restart it during shutdown.
                pending = tuple(self.tasks)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for writer in tuple(self.clients):
                    writer.close()
                # Recent Python versions also wait for active client sockets.
                await server.wait_closed()
                await self.stop()
                self.mpris.stop()
                path.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    asyncio.run(Bridge().run())
