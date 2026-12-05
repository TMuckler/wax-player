"""Regressions found during the Navidrome port review."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.bridge import Bridge
from backend.player import Player, check_stream_transport
from backend.navidrome import Error, credentials, private_json


class FakePlayer:
    def __init__(self, callback):
        self.callback = callback
        self.commands = []
        self.loads = []

    async def start(self, *, direct_http=False): pass
    async def stop(self): pass
    async def command(self, *args): self.commands.append(args)
    async def load(self, url, position=0): self.loads.append((url, position))


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kwargs = dict(runtime=self.root / "run", config=self.root / "connection.json",
                           state=self.root / "session.json", cache=self.root / "cache", player_factory=FakePlayer)
        self.config = credentials("http://127.0.0.1:12345", "test", "test-only")
        private_json(self.kwargs["config"], self.config)
        self.bridge = Bridge(**self.kwargs)
        self.bridge.account["signedIn"] = True
        self.bridge.status = "ready"
        self.bridge.api.request = AsyncMock(return_value={"status": "ok"})
        self.bridge.api.cover = AsyncMock(return_value="")
        self.bridge.items = [{"trackId": "one", "title": "One", "duration": 120}, {"trackId": "two", "title": "Two", "duration": 120}]
        self.bridge.index = 0
        self.bridge.loaded = self.bridge.playing = True

    async def asyncTearDown(self):
        for task in tuple(self.bridge.tasks): task.cancel()
        await asyncio.gather(*self.bridge.tasks, return_exceptions=True)
        self.tmp.cleanup()

    async def test_insecure_signin_does_not_send_credentials_or_replace_account(self):
        api = self.bridge.api
        before = self.kwargs["config"].read_bytes()
        with patch("backend.navidrome.Client.request", new_callable=AsyncMock) as request:
            with self.assertRaisesRegex(Error, "https-required"):
                await self.bridge.dispatch("connection.save", {
                    "url": "http://192.168.1.2:4533", "username": "test", "password": "test-only"})
            request.assert_not_awaited()
        self.assertIs(self.bridge.api, api)
        self.assertEqual(self.kwargs["config"].read_bytes(), before)
        self.assertTrue(self.bridge.playing)

    async def test_saved_insecure_connection_cannot_start_or_restore_playback(self):
        config = dict(self.config, url="http://example.com/music")
        private_json(self.kwargs["config"], config)
        private_json(self.kwargs["state"], {
            "identity": config["url"] + "\0test", "items": self.bridge.items,
            "index": 0, "playing": True})
        with patch("backend.navidrome.Client.request", new_callable=AsyncMock) as request:
            other = Bridge(**self.kwargs)
            await other.start()
            request.assert_not_awaited()
        self.assertIsNone(other.api)
        self.assertFalse(other.account["signedIn"])
        self.assertEqual(other.status, "unconfigured")
        self.assertEqual(other.items, [])
        self.assertEqual(other.player.loads, [])

    async def test_failed_track_replacement_stops_old_audio_and_publishes_state(self):
        self.bridge.api.song = AsyncMock(return_value={"trackId": "new", "duration": 10})
        self.bridge.player.load = AsyncMock(side_effect=Error("playback-error"))
        emitted = []
        self.bridge.emit = lambda event, data: emitted.append((event, data))
        with self.assertRaises(Error):
            await self.bridge.dispatch("play", {"trackId": "new"})
        self.assertIn(("stop",), self.bridge.player.commands)
        self.assertFalse(self.bridge.loaded)
        self.assertFalse(self.bridge.playing)
        self.assertTrue(any(e == "queue" for e, d in emitted))
        self.assertTrue(any(e == "player" and d["trackId"] == "new" and d["playbackStatus"] == "Stopped" for e, d in emitted))
        self.assertEqual(self.bridge.error, "playback-error")

    async def test_stop_during_restart_ping_prevents_session_autoplay(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def ping(endpoint):
            entered.set()
            await release.wait()

        self.bridge.api.request = ping
        restart = asyncio.create_task(self.bridge.dispatch("engine.restart", {}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "stop"}), 1)
        finally:
            release.set()
        await restart
        self.assertEqual(self.bridge.status, "ready")
        self.assertEqual(self.bridge.player.loads, [])
        self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")

    async def test_late_signin_after_signout_cannot_restore_account(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def ping(*args):
            entered.set()
            await release.wait()

        with patch("backend.navidrome.Client.request", ping):
            connect = asyncio.create_task(self.bridge.dispatch("connection.save", {
                "url": self.config["url"], "username": "test", "password": "test-only"}))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "pause"}), 1)
                self.assertFalse(self.bridge.playing)
                await self.bridge.dispatch("signout", {})
            finally:
                release.set()
            with self.assertRaisesRegex(Error, "superseded"):
                await connect
        self.assertFalse(self.bridge.account["signedIn"])
        self.assertFalse(self.kwargs["config"].exists())

    async def test_failed_start_cleans_up_player(self):
        self.bridge.status = "stopped"
        self.bridge.player.command = AsyncMock(side_effect=Error("playback-error"))
        self.bridge.player.stop = AsyncMock()
        with self.assertRaises(Error):
            await self.bridge.start()
        self.bridge.player.stop.assert_awaited_once()
        self.assertFalse(self.bridge.loaded)
        self.assertFalse(self.bridge.playing)
        self.assertEqual(self.bridge.status, "stopped")

    async def test_disconnected_buffered_attach_does_not_hold_ui_lease(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"id":1,"op":"ui.attach"}\n')
        reader.feed_eof()
        writer = MagicMock()
        writer.is_closing.return_value = False
        writer.transport.get_write_buffer_size.return_value = 0
        await self.bridge.client(reader, writer)
        self.assertNotIn(writer, self.bridge.ui)

    async def test_shutdown_cancels_pending_client_mutations(self):
        self.bridge.want_running = False
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def pending(op, args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.bridge.dispatch = pending
        with patch("backend.mpris.Mpris"):
            runner = asyncio.create_task(self.bridge.run())
            path = self.bridge.runtime / "bridge.sock"
            for _ in range(100):
                if path.exists(): break
                await asyncio.sleep(0.01)
            reader, writer = await asyncio.open_unix_connection(path)
            try:
                writer.write(b'{"id":1,"op":"pending"}\n')
                await writer.drain()
                await asyncio.wait_for(entered.wait(), 1)
                self.bridge.done.set()
                await asyncio.wait_for(runner, 2)
                self.assertTrue(cancelled.is_set(), "client mutation survived bridge shutdown")
            finally:
                writer.close()
                await writer.wait_closed()
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)

    async def test_replaced_mpv_entry_cannot_complete_new_load(self):
        player = Player(lambda event: None)
        player.closing = True
        reader = asyncio.StreamReader()
        submitted = asyncio.Event()

        async def loadfile(*args):
            submitted.set()
            return {"playlist_entry_id": 2}

        def event(name, **fields):
            reader.feed_data((json.dumps({"event": name, **fields}) + "\n").encode())

        player.command = loadfile
        reading = asyncio.create_task(player.read(reader))
        load = asyncio.create_task(player.load("stream"))
        try:
            await submitted.wait()
            event("start-file", playlist_entry_id=1)
            event("file-loaded")
            event("end-file", reason="error", playlist_entry_id=1)
            await asyncio.sleep(0)
            event("start-file", playlist_entry_id=2)
            await asyncio.sleep(0)
            self.assertFalse(load.done())
            event("file-loaded")
            await asyncio.wait_for(load, 1)
        finally:
            reader.feed_eof()
            await reading
            await asyncio.gather(load, return_exceptions=True)

    async def test_unsupported_runtime_stops_before_starting_playback(self):
        for line in (b"libavformat 62.3.100", b"libavformat 63.1.101 (runtime 62.3.100)",
                     b"libavformat 62.12.100 (runtime unknown)", b""):
            with self.subTest(line=line), patch("backend.player.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=line)), patch(
                    "backend.player.asyncio.create_subprocess_exec") as launch:
                with self.assertRaisesRegex(Error, "mpv-redirect-support"):
                    await Player(lambda event: None).start()
                launch.assert_not_called()

    def test_supported_runtime_including_build_version_mismatch(self):
        for line in (b"   libavformat 62.12.100", b"libavformat 62.3.100 (runtime 62.12.100)"):
            with self.subTest(line=line), patch("backend.player.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=line)):
                check_stream_transport("/usr/bin/mpv")

    async def test_late_stream_completion_after_stop_is_ignored(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_load(url, position):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Model a completion already in flight when Stop was accepted.
                await release.wait()

        self.bridge.player.load = delayed_load
        play = asyncio.create_task(self.bridge.dispatch("queue.jump", {"index": 1}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "stop"}), 1)
        finally:
            release.set()
        with self.assertRaisesRegex(Error, "superseded"):
            await play
        self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")
        self.assertFalse(self.bridge.buffering)
        self.bridge.api.request.assert_not_awaited()

    async def test_queue_jump_waiting_for_cover_cannot_undo_stop(self):
        entered = asyncio.Event()

        async def cover(ident):
            entered.set()
            await asyncio.Event().wait()

        self.bridge.api.cover = cover
        jump = asyncio.create_task(self.bridge.dispatch("queue.jump", {"index": 1}))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "stop"}), 1)
        with self.assertRaisesRegex(Error, "superseded"):
            await asyncio.wait_for(jump, 1)
        self.assertEqual(self.bridge.player.loads, [])
        self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")

    async def test_slow_queue_import_allows_pause_and_stop(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(ident):
            entered.set()
            await release.wait()
            return [{"trackId": "three"}]
        self.bridge.api.playlist_tracks = delayed
        task = asyncio.create_task(self.bridge.dispatch("queue.add", {"playlistId": "album:1"}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            for action in ("pause", "stop"):
                await asyncio.wait_for(self.bridge.dispatch("transport", {"action": action}), 1)
            self.assertFalse(self.bridge.loaded)
        finally:
            release.set()
            await task
        self.assertEqual(self.bridge.items[-1]["trackId"], "three")
        self.assertFalse(self.bridge.playing)

    async def test_play_import_cannot_override_later_pause(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(cover_id):
            entered.set()
            await release.wait()
            return ""
        self.bridge.api.cover = delayed
        self.bridge.api.playlist_tracks = AsyncMock(return_value=[{"trackId": "three"}])
        task = asyncio.create_task(self.bridge.dispatch("play", {"playlistId": "album:1"}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "pause"}), 1)
        finally:
            release.set()
        with self.assertRaisesRegex(Error, "superseded"):
            await task
        self.assertEqual(self.bridge.current["trackId"], "one")
        self.assertFalse(self.bridge.playing)

    async def test_late_radio_results_cannot_override_pause_or_stop(self):
        before = list(self.bridge.items)
        self.bridge.api.song = AsyncMock(return_value={"trackId": "seed"})
        for action in ("pause", "stop"):
            with self.subTest(action=action):
                entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def recommendations(endpoint, **args):
                    entered.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                    return {"similarSongs2": {"song": [{"id": "late"}]}}

                self.bridge.api.request = recommendations
                radio = asyncio.create_task(self.bridge.dispatch("radio", {"trackId": "seed"}))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    await asyncio.wait_for(self.bridge.dispatch("transport", {"action": action}), 1)
                    await asyncio.wait_for(cancelled.wait(), 1)
                finally:
                    release.set()
                with self.assertRaisesRegex(Error, "superseded"):
                    await radio
                self.assertEqual(self.bridge.items, before)
                self.assertFalse(self.bridge.playing)
                self.assertEqual(self.bridge.player.loads, [])

    async def test_artist_lookup_cannot_resume_after_transport(self):
        for action in ("pause", "stop"):
            entered, finished = asyncio.Event(), asyncio.Event()

            async def artist(endpoint, **params):
                self.assertEqual((endpoint, params), ("getArtist", {"id": "ar1"}))
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    finished.set()

            self.bridge.api.request = artist
            play = asyncio.create_task(self.bridge.dispatch("play", {"playlistId": "artist:ar1", "shuffle": True}))
            await asyncio.wait_for(entered.wait(), 1)
            await self.bridge.dispatch("transport", {"action": action})
            with self.assertRaisesRegex(Error, "superseded"):
                await asyncio.wait_for(play, 1)
            self.assertTrue(finished.is_set())
            self.assertEqual(self.bridge.current["trackId"], "one")
            self.assertFalse(self.bridge.player.loads)

    async def test_artwork_io_failure_during_queue_jump_does_not_stall_playback(self):
        self.bridge.api.cover = AsyncMock(side_effect=OSError("cache unavailable"))
        await self.bridge.dispatch("queue.jump", {"index": 1})
        self.assertTrue(self.bridge.loaded)
        self.assertFalse(self.bridge.buffering)
        self.assertEqual(self.bridge.current["thumb"], "")

    async def test_unwritable_session_still_publishes_completed_playback(self):
        self.bridge.state_path.mkdir()
        await self.bridge.dispatch("queue.jump", {"index": 1})
        self.assertTrue(self.bridge.playing)
        self.assertFalse(self.bridge.buffering)
        self.assertEqual(self.bridge.error, "session-save-failed")

    async def test_stream_io_failure_clears_buffering_and_reports_stopped(self):
        self.bridge.player.load = AsyncMock(side_effect=OSError("IPC closed"))
        with self.assertRaisesRegex(Error, "playback-error"):
            await self.bridge.dispatch("queue.jump", {"index": 1})
        self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")
        self.assertFalse(self.bridge.buffering)

    async def test_import_cannot_commit_to_a_different_account(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(ident):
            entered.set()
            await release.wait()
            return [{"trackId": "three"}]
        self.bridge.api.playlist_tracks = delayed
        task = asyncio.create_task(self.bridge.dispatch("queue.add", {"playlistId": "album:1"}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(self.bridge.dispatch("signout", {}), 1)
        finally:
            release.set()
        with self.assertRaisesRegex(Error, "account-changed"):
            await task
        self.assertEqual(self.bridge.items, [])
        self.assertFalse(self.kwargs["state"].exists())

    async def test_import_deadline_applies_while_waiting_to_commit(self):
        fetched = asyncio.Event()
        async def tracks(ident):
            fetched.set()
            return [{"trackId": "three"}]
        self.bridge.api.playlist_tracks = tracks
        async with self.bridge.lock:
            args = {"playlistId": "album:1", "deadlineMs": time.time() * 1000 + 100}
            task = asyncio.create_task(self.bridge.dispatch("queue.add", args))
            await asyncio.wait_for(fetched.wait(), 1)
            with self.assertRaisesRegex(Error, "timeout"):
                await asyncio.wait_for(task, 1)
        self.assertEqual(self.bridge.queue_version, 0)
        self.assertEqual([track["trackId"] for track in self.bridge.items], ["one", "two"])

    async def test_socket_import_timeout_and_disconnect_leave_queue_untouched(self):
        before = list(self.bridge.items)
        for disconnect in (False, True):
            entered, cancelled = asyncio.Event(), asyncio.Event()
            async def delayed(ident):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            self.bridge.api.playlist_tracks = delayed
            reader = asyncio.StreamReader()
            writer = MagicMock()
            writer.is_closing.return_value = False
            writer.transport.get_write_buffer_size.return_value = 0
            args = {"playlistId": "playlist:1"}
            if not disconnect:
                args["deadlineMs"] = int(time.time() * 1000) + 100
            reader.feed_data((json.dumps({"id": 7, "op": "queue.add", "args": args}) + "\n").encode())
            task = asyncio.create_task(self.bridge.client(reader, writer))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                if disconnect:
                    reader.feed_eof()
                await asyncio.wait_for(cancelled.wait(), 1)
            finally:
                reader.feed_eof()
                await task
            if not disconnect:
                self.assertIn({"id": 7, "ok": False, "error": "timeout"},
                              [json.loads(call.args[0]) for call in writer.write.call_args_list])
            self.assertEqual(self.bridge.items, before)
            self.assertEqual(self.bridge.queue_version, 0)

    async def test_slow_favorite_request_does_not_block_pause(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return {"status": "ok"}
        self.bridge.api.request = delayed
        favorite = asyncio.create_task(self.bridge.dispatch("like", {"trackId": "one", "status": "LIKE"}))
        try:
            await entered.wait()
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "pause"}), 0.2)
            self.assertFalse(self.bridge.playing)
        finally:
            release.set()
            await favorite

    async def test_favorite_completion_after_signout_does_not_change_queue(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
        self.bridge.api.request = delayed
        favorite = asyncio.create_task(self.bridge.dispatch("like", {"trackId": "one", "status": "LIKE"}))
        try:
            await entered.wait()
            await asyncio.wait_for(self.bridge.dispatch("signout", {}), 0.2)
        finally:
            release.set()
        with self.assertRaises(Error):
            await favorite
        self.assertEqual(self.bridge.items, [])
        self.assertFalse(self.kwargs["state"].exists())

    def test_valid_saved_queue_restores(self):
        self.bridge.position, self.bridge.volume = 37, 42
        self.bridge.save()
        restored = Bridge(**self.kwargs)
        self.assertEqual(restored.items, self.bridge.items)
        self.assertEqual((restored.index, restored.position, restored.volume), (0, 37, 42))
        self.assertTrue(restored.resume_playing)

    async def test_late_eof_during_replacement_does_not_skip_new_track(self):
        async with self.bridge.lock:
            self.bridge.loaded = False
            self.bridge.player_event({"event": "end-file", "reason": "eof"})
            self.bridge.index = 1
            self.bridge.loaded = self.bridge.playing = True
        await asyncio.gather(*self.bridge.tasks, return_exceptions=True)
        self.assertTrue(self.bridge.loaded, "the replacement track was stopped by the old track's EOF")
        self.assertEqual(self.bridge.player.commands, [])

    def test_invalid_saved_queue_is_discarded_atomically(self):
        identity = self.config["url"] + "\0" + self.config["username"]
        for saved in ([], {"identity": identity, "items": [None], "index": 0},
                      {"identity": identity, "items": [{"trackId": "one"}], "index": 0.5},
                      {"identity": identity, "items": [{"trackId": "one"}], "index": 0, "volume": "broken"}):
            with self.subTest(saved=saved):
                private_json(self.kwargs["state"], saved)
                bridge = Bridge(**self.kwargs)
                self.assertEqual(bridge.items, [])
                self.assertEqual(bridge.snapshot()["playbackStatus"], "Stopped")
                self.assertIsNotNone(bridge.api, "a corrupt queue must not lose connection settings")

    async def test_cached_cover_missing_after_restart_is_refetched(self):
        self.bridge.items[0].update(coverId="cover", thumb=(self.root / "evicted.img").as_uri())
        await self.bridge.dispatch("queue.jump", {"index": 0})
        self.bridge.api.cover.assert_awaited_once_with("cover")

    async def test_signout_session_cleanup_failure_leaves_account_signed_out(self):
        bridge = self.bridge
        bridge.state_path.mkdir()
        with self.assertRaisesRegex(Error, "session-delete-failed"):
            await bridge.dispatch("signout", {})
        self.assertFalse(bridge.config_path.exists())
        self.assertFalse(bridge.account["signedIn"])
        self.assertIsNone(bridge.api)
        self.assertEqual(bridge.items, [])
        self.assertEqual((await bridge.dispatch("engine.start", {}))["status"], "unconfigured")
        bridge.state_path.rmdir()
        await bridge.dispatch("signout", {})

    async def test_seeked_reports_clamped_position(self):
        self.bridge.duration = 120
        signals = []
        class Mpris:
            def seeked(self, seconds): signals.append(seconds)
        self.bridge.mpris = Mpris()
        await self.bridge.dispatch("seek", {"seconds": 500})
        self.assertEqual(self.bridge.player.commands[-1], ("seek", 120, "absolute+exact"))
        self.assertEqual(signals, [120])


if __name__ == "__main__":
    unittest.main()
