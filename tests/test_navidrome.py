"""Hermetic API + real mpv tests. No user server, speakers, or desktop changes."""
import asyncio
import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import wave
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.bridge import Bridge
from backend.navidrome import Client, Error, base_url, credentials, trim_cache
from backend.player import Player

SONG = "b2a946dc-414d-45ef-986e-429b90d28115"
SONG2 = "721dfbc46faf6921a634107068b0c3e7"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Zl1sAAAAASUVORK5CYII=")


def song(ident=SONG):
    return {"id": ident, "title": "First" if ident == SONG else "Second", "artist": "Artist", "artistId": "ar1",
            "album": "Album", "albumId": "al1", "coverArt": "cover1", "duration": 8, "starred": "2026-01-01"}


def wav_data(seconds=8):
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(8000)
        f.writeframes(b"\0\0" * int(8000 * seconds))
    return out.getvalue()


class Server:
    def __init__(self, tls=None):
        self.calls = []
        self.fail_auth = False
        self.old_lyrics = False
        self.redirect = False
        self.stream_redirect = None
        self.audio = wav_data()
        self.stream_gate = None
        self.stream_ranges = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        scheme = "https" if tls is not None else "http"
        self.url = f"{scheme}://127.0.0.1:{self.server.server_port}/music"

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()

    def handler(self):
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                endpoint = parsed.path.rsplit("/", 1)[-1].removesuffix(".view")
                fixture.calls.append((endpoint, query))
                if not parsed.path.startswith("/music/rest/"):
                    self.send_error(404); return
                if fixture.redirect:
                    self.send_response(302); self.send_header("Location", "http://127.0.0.1:1/stolen"); self.end_headers(); return
                token = hashlib.md5(("test password" + query.get("s", [""])[0]).encode()).hexdigest()
                if fixture.fail_auth or query.get("t") != [token] or query.get("u") != ["test"]:
                    self.json({"status": "failed", "error": {"code": 40}}); return
                album = {"id": "al1", "name": "Album", "artist": "Artist", "artistId": "ar1", "song": [song(), song(SONG2)], "coverArt": "cover1"}
                playlist = {"id": "pl1", "name": "My playlist", "entry": [song(), song(), song(SONG2)]}
                if endpoint == "stream":
                    fixture.stream_ranges.append(self.headers.get("Range", ""))
                    if fixture.stream_redirect:
                        self.send_response(fixture.stream_redirect)
                        self.send_header("Location", "/music/rest/alternate")
                        self.end_headers()
                        return
                    if fixture.stream_gate and query["id"] == [SONG]:
                        fixture.stream_gate.wait(5)
                    data = fixture.audio
                    offset = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
                    ranged = "Range" in self.headers
                    self.send_response(206 if ranged else 200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(data) - offset))
                    self.send_header("Accept-Ranges", "bytes")
                    if ranged:
                        self.send_header("Content-Range", f"bytes {offset}-{len(data)-1}/{len(data)}")
                    self.end_headers()
                    try: self.wfile.write(data[offset:])
                    except (BrokenPipeError, ConnectionResetError): pass
                    return
                if endpoint == "getCoverArt":
                    self.send_response(200); self.send_header("Content-Type", "image/png")
                    self.end_headers(); self.wfile.write(PNG); return
                payload = {}
                if endpoint == "getSong": payload = {"song": song(query["id"][0])}
                elif endpoint == "search3":
                    offset = int(query.get("songOffset", ["0"])[0])
                    payload = {"searchResult3": {"song": [song()] if offset == 0 else [], "album": [album], "artist": [{"id": "ar1", "name": "Artist"}]}}
                elif endpoint == "getAlbum": payload = {"album": album}
                elif endpoint == "getArtist": payload = {"artist": {"id": "ar1", "name": "Artist", "album": [album]}}
                elif endpoint == "getArtists": payload = {"artists": {"index": [{"artist": [{"id": "ar1", "name": "Artist"}]}]}}
                elif endpoint == "getAlbumList2": payload = {"albumList2": {"album": [album]}}
                elif endpoint == "getStarred2": payload = {"starred2": {"song": [song()]}}
                elif endpoint == "getPlaylists": payload = {"playlists": {"playlist": [playlist]}}
                elif endpoint in ("getPlaylist", "createPlaylist"): payload = {"playlist": playlist}
                elif endpoint == "getSimilarSongs2": payload = {"similarSongs2": {"song": []}}
                elif endpoint == "getRandomSongs": payload = {"randomSongs": {"song": [song(SONG2)]}}
                elif endpoint == "getLyricsBySongId":
                    if fixture.old_lyrics:
                        self.json({"status": "failed", "error": {"code": 0}}); return
                    payload = {"lyricsList": {"structuredLyrics": [{"synced": True, "offset": 100, "line": [{"start": 0, "value": "One"}, {"start": 1000, "value": "Two"}]}]}}
                elif endpoint == "getLyrics": payload = {"lyrics": {"value": "Plain lyrics"}}
                self.json(dict(status="ok", version="1.16.1", **payload))

            def json(self, body):
                data = json.dumps({"subsonic-response": body}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        return Handler


class NavidromeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.server = Server()
        self.client = Client(credentials(self.server.url, "test", "test password"), self.root / "cache")

    async def asyncTearDown(self):
        await asyncio.to_thread(self.server.close)
        self.tmp.cleanup()

    async def test_auth_base_path_and_opaque_ids(self):
        item = await self.client.song(SONG)
        self.assertEqual(item["trackId"], SONG)
        self.assertEqual(item["album"]["id"], "album:al1")
        self.assertTrue(item["thumb"].startswith("file:///"))
        self.assertNotIn("test password", json.dumps(self.client.config))
        endpoint, query = self.server.calls[0]
        self.assertEqual(endpoint, "getSong")
        self.assertEqual(query["id"], [SONG])
        self.assertNotIn("p", query)

    async def test_cover_is_cached_and_model_contains_no_token(self):
        a = await self.client.song(SONG)
        b = await self.client.song(SONG)
        self.assertEqual(a["thumb"], b["thumb"])
        self.assertEqual(sum(ep == "getCoverArt" for ep, _ in self.server.calls), 1)
        self.assertNotIn(self.client.config["token"], json.dumps(a))

    async def test_api_errors_and_redirects_are_sanitized(self):
        self.server.fail_auth = True
        with self.assertRaisesRegex(Error, "auth-failed"):
            await self.client.request("ping")
        self.server.fail_auth = False; self.server.redirect = True
        with self.assertRaisesRegex(Error, "server-redirect"):
            await self.client.request("ping")

    async def test_unwritable_cache_falls_back_to_track_without_art(self):
        self.client.cache.parent.mkdir()
        self.client.cache.write_text("directory unavailable")
        item = await self.client.song(SONG)
        self.assertEqual(item["trackId"], SONG)
        self.assertEqual(item["thumb"], "")
        self.assertFalse(self.client.art_tasks)

    async def test_cache_operations_leave_linked_directories_alone(self):
        outside = self.root / "other"
        outside.mkdir()
        image = outside / "other.img"
        image.write_bytes(b"keep")
        self.client.cache.parent.mkdir()
        self.client.cache.symlink_to(outside)
        self.assertEqual(await self.client.cover("cover1"), "")
        trim_cache(self.client.cache.parent, keep=0)
        self.assertEqual(list(outside.iterdir()), [image])
        self.assertEqual(image.read_bytes(), b"keep")

    async def test_cancelled_requests_keep_shared_capacity_until_workers_exit(self):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        slots = asyncio.Semaphore(1)
        first = Client(self.client.config, self.root, slots)
        second = Client(self.client.config, self.root, slots)
        calls = []

        def held(endpoint, params, binary, deadline):
            calls.append(endpoint)
            loop.call_soon_threadsafe(entered.set)
            release.wait(3)
            raise Error("server-unreachable")

        for client in (first, second):
            client._get = held
        request = asyncio.create_task(first.cover("held-art"))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            with patch("backend.navidrome.REQUEST_TIMEOUT", 0.15):
                with self.assertRaisesRegex(Error, "timeout"):
                    await second.request("ping")
            self.assertEqual(calls, ["getCoverArt"])
        finally:
            release.set()
        with self.assertRaisesRegex(Error, "server-unreachable"):
            await asyncio.wait_for(second.request("ping"), 1)
        self.assertEqual(calls, ["getCoverArt", "ping"])

    async def test_unknown_length_response_is_bounded(self):
        async def oversized(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + b" " * 2048)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(oversized, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            client = Client(dict(self.client.config, url=f"http://127.0.0.1:{port}"), self.root)
            with patch("backend.navidrome.API_BYTES", 1024):
                with self.assertRaisesRegex(Error, "response-too-large"):
                    await client.request("ping")

    async def test_deadline_includes_slow_headers_and_trickling_body(self):
        for headers in (False, True):
            closed = asyncio.Event()
            arrived = asyncio.Event()

            async def slow(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    arrived.set()
                    writer.write(b"HTTP/1.1 200 OK\r\n")
                    if not headers:
                        writer.write(b"Content-Type: application/json\r\n\r\n")
                    while True:
                        writer.write(b"X-Test: waiting\r\n" if headers else b" ")
                        await writer.drain()
                        await asyncio.sleep(0.03)
                except (OSError, asyncio.IncompleteReadError):
                    pass
                finally:
                    writer.close()
                    with contextlib.suppress(OSError):
                        await writer.wait_closed()
                    closed.set()

            server = await asyncio.start_server(slow, "127.0.0.1", 0)
            async with server:
                port = server.sockets[0].getsockname()[1]
                client = Client(dict(self.client.config, url=f"http://127.0.0.1:{port}"), self.root)
                with patch("backend.navidrome.REQUEST_TIMEOUT", 0.3):
                    with self.assertRaisesRegex(Error, "timeout"):
                        await asyncio.wait_for(client.request("ping"), 1.5)
                self.assertTrue(arrived.is_set())
                await asyncio.wait_for(closed.wait(), 1)
                await asyncio.wait_for(client.slots.acquire(), 1)
                client.slots.release()

    async def test_browse_search_and_library(self):
        results = await self.client.search("playlist", "playlists")
        self.assertEqual(results["playlists"][0]["browseId"], "playlist:pl1")
        self.assertEqual(len((await self.client.browse("album:al1"))["tracks"]), 2)
        self.assertEqual(len(await self.client.playlist_tracks("artist:ar1")), 2)
        self.assertEqual(len((await self.client.home())["sections"]), 3)
        self.assertEqual((await self.client.library("songs"))["tracks"][0]["like"], "LIKE")
        self.assertEqual((await self.client.library("albums"))["sections"][0]["more"]["browseId"], "albums:alphabeticalByName")

    async def test_timed_lyrics_and_legacy_fallback(self):
        lyrics = await self.client.lyrics(SONG)
        self.assertEqual(lyrics["kind"], "timed")
        self.assertEqual(lyrics["lines"][1], {"t": 900, "text": "Two"})
        self.server.old_lyrics = True
        self.assertEqual((await self.client.lyrics(SONG))["text"], "Plain lyrics")

    async def test_recently_added_album_can_be_opened(self):
        page = await self.client.library("newest")
        endpoint, query = self.server.calls[0]
        self.assertEqual((endpoint, query["type"]), ("getAlbumList2", ["newest"]))
        album = page["sections"][0]["items"][0]
        self.assertEqual(album["playlistId"], album["browseId"])
        tracks = (await self.client.browse(album["browseId"]))["tracks"]
        self.assertEqual([t["trackId"] for t in tracks], [SONG, SONG2])

    def test_reject_invalid_urls(self):
        for url in ("file:///tmp/music", "https://user:pass@example.com", "https://example.com?token=secret", "not a url"):
            with self.subTest(url=url), self.assertRaises(Error): base_url(url)


class TransportPolicyTests(unittest.TestCase):
    def test_https_and_numeric_loopback_are_allowed(self):
        for url in ("https://music.example.com/navidrome", "https://192.168.1.2:4533",
                    "http://127.0.0.1:4533/music", "http://127.1.2.3:4533", "http://[::1]:4533"):
            with self.subTest(url=url):
                config = credentials(url + "/", "test", "test-only")
                client = Client(config, "/tmp/wax-unused-cache")
                for endpoint in ("ping", "stream", "getCoverArt"):
                    self.assertTrue(client.url(endpoint).startswith(url + "/rest/"))

    def test_remote_http_is_rejected_for_new_and_saved_credentials(self):
        for host in ("example.com", "192.168.1.2", "10.0.0.2", "172.16.0.2", "169.254.1.2",
                     "100.64.1.2", "music.example.ts.net",
                     "0.0.0.0", "[::]", "[2001:db8::1]", "localhost", "localhost.",
                     "127.0.0.1.example.com", "127.1", "2130706433", "0x7f000001",
                     "%31%32%37.0.0.1", "[::ffff:127.0.0.1]", "[::1%25eth0]"):
            url = "http://" + host + ":4533/music"
            with self.subTest(url=url):
                with self.assertRaisesRegex(Error, "https-required"):
                    credentials(url, "test", "test-only")
                with self.assertRaisesRegex(Error, "https-required"):
                    Client(dict(url=url, username="test", salt="salt", token="token"), "/tmp/wax-unused-cache")

    def test_malformed_urls_raise_sanitized_errors(self):
        for url in ("https://[invalid", "https://example.com:bad", "http://@127.0.0.1",
                    "https://example.com?token=secret", "https://user:secret@example.com"):
            with self.subTest(url=url), self.assertRaisesRegex(Error, "bad-server-url"):
                base_url(url)


@unittest.skipUnless(Path("/usr/bin/mpv").exists(), "mpv is required for playback integration tests")
class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await NavidromeTests.asyncSetUp(self)
        self.bridge = Bridge(runtime=self.root / "run", config=self.root / "connection.json",
                             state=self.root / "session.json", cache=self.root / "cache",
                             player_factory=lambda cb: Player(cb, extra_args=("--ao=null",)))
        await self.bridge.dispatch("connection.save", {"url": self.server.url, "username": "test", "password": "test password"})

    async def asyncTearDown(self):
        await self.bridge.stop()
        await asyncio.gather(*self.bridge.tasks, return_exceptions=True)
        await NavidromeTests.asyncTearDown(self)

    async def until(self, condition, timeout=4):
        async with asyncio.timeout(timeout):
            while not condition(): await asyncio.sleep(0.03)

    async def test_full_quit_reaps_real_mpv_and_removes_socket(self):
        await self.bridge.dispatch("play", {"trackId": SONG})
        process = self.bridge.player.process
        self.assertIsNone(process.returncode)
        self.bridge.want_running = False
        with patch("backend.mpris.Mpris"):
            runner = asyncio.create_task(self.bridge.run())
            path = self.bridge.runtime / "bridge.sock"
            try:
                await self.until(path.exists)
                await self.bridge.dispatch("app.quit", {})
                await asyncio.wait_for(runner, 5)
                self.assertIsNotNone(process.returncode)
                self.assertFalse(path.exists())
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)

    async def test_loopback_api_art_and_stream_bypass_proxy(self):
        proxy = Server()
        proxy_url = proxy.url.removesuffix("/music")
        env = {key: proxy_url for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")}
        env.update(no_proxy="", NO_PROXY="")
        try:
            with patch.dict(os.environ, env):
                await self.bridge.dispatch("engine.restart", {})
                await self.bridge.dispatch("play", {"trackId": SONG})
            self.assertFalse(proxy.calls)
            endpoints = {ep for ep, _ in self.server.calls}
            self.assertTrue({"getSong", "getCoverArt", "stream"} <= endpoints)
        finally:
            await asyncio.to_thread(proxy.close)

    async def test_playback_verifies_tls_certificates(self):
        self.assertTrue(await self.bridge.player.command("get_property", "tls-verify"))

    async def test_playback_rejects_stream_redirects_and_recovers(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.server.stream_redirect = status
                self.server.calls.clear()
                with self.assertRaisesRegex(Error, "playback-error"):
                    await self.bridge.dispatch("play", {"trackId": SONG})
                endpoints = [name for name, _ in self.server.calls]
                self.assertIn("stream", endpoints)
                self.assertNotIn("alternate", endpoints)
                self.assertFalse(self.bridge.buffering)
                self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")
        self.server.stream_redirect = None
        await self.bridge.dispatch("play", {"trackId": SONG2})
        await self.until(lambda: self.bridge.position > 0.1)

    @unittest.skipUnless(Path("/usr/bin/openssl").exists(), "openssl is required for the TLS fixture")
    async def test_verified_https_stream_plays_directly_and_rejects_redirect(self):
        cert, key = self.root / "server.pem", self.root / "server.key"
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server = Server(tls)
        self.addAsyncCleanup(asyncio.to_thread, server.close)
        bridge = self.bridge
        with patch.dict(os.environ, CURL_CA_BUNDLE=str(cert), no_proxy="127.0.0.1", NO_PROXY="127.0.0.1"):
            await bridge.dispatch("connection.save", {"url": server.url, "username": "test", "password": "test password"})
            with self.assertRaisesRegex(Error, "playback-error"):
                await bridge.dispatch("play", {"trackId": SONG})
            self.assertFalse(server.stream_ranges)
            bridge.player.extra_args += ("--tls-ca-file=" + str(cert),)
            await bridge.dispatch("engine.restart", {})
            await bridge.dispatch("play", {"trackId": SONG})
            await self.until(lambda: bridge.position > 0.1)
            server.stream_redirect = 302
            server.calls.clear()
            with self.assertRaisesRegex(Error, "playback-error"):
                await bridge.dispatch("play", {"trackId": SONG2})
            endpoints = [name for name, _ in server.calls]
            self.assertIn("stream", endpoints)
            self.assertNotIn("alternate", endpoints)

    async def test_seek_range_request_also_rejects_redirect(self):
        bridge = self.bridge
        bridge.player.extra_args += ("--cache=no", "--demuxer-max-bytes=64KiB", "--demuxer-readahead-secs=0")
        await bridge.dispatch("engine.restart", {})
        self.server.audio = wav_data(120)
        await bridge.dispatch("play", {"trackId": SONG})
        await self.until(lambda: bridge.position > 0.1)
        await bridge.dispatch("transport", {"action": "pause"})
        self.server.stream_ranges.clear()
        self.server.stream_redirect = 307
        seek_finished = asyncio.Event()

        def observe(event):
            bridge.player_event(event)
            if event.get("event") == "playback-restart" and self.server.stream_ranges:
                seek_finished.set()

        bridge.player.on_event = observe
        await bridge.dispatch("seek", {"seconds": 100})
        await asyncio.wait_for(seek_finished.wait(), 4)
        self.assertRegex(self.server.stream_ranges[0], r"^bytes=[1-9]\d*-")
        self.assertNotIn("alternate", [name for name, _ in self.server.calls])

    async def test_real_play_pause_seek_volume_and_eq(self):
        await self.bridge.dispatch("play", {"trackId": SONG})
        await self.until(lambda: self.bridge.position > 0.1)
        await self.bridge.dispatch("transport", {"action": "pause"})
        self.assertFalse(self.bridge.playing)
        await self.bridge.dispatch("seek", {"seconds": 3})
        await self.until(lambda: abs(self.bridge.position - 3) < 0.2)
        await self.bridge.dispatch("volume", {"level": 37})
        await self.until(lambda: self.bridge.volume == 37)
        await self.bridge.dispatch("eq.set", {"bands": [1] * 10, "preamp": -3, "loudness": True})
        filters = await self.bridge.player.command("get_property", "af")
        self.assertTrue(filters)
        await self.bridge.dispatch("transport", {"action": "play"})
        await self.until(lambda: self.bridge.position > 3.1)

    async def start_delayed_stream(self):
        self.server.stream_gate = threading.Event()
        task = asyncio.create_task(self.bridge.dispatch("play", {"trackId": SONG}))
        self.addCleanup(self.server.stream_gate.set)
        await self.until(lambda: any(ep == "stream" for ep, _ in self.server.calls))
        return task

    async def test_pause_before_mpv_loads_stream_stays_paused(self):
        play = await self.start_delayed_stream()
        try:
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "pause"}), 1)
            self.assertTrue(await self.bridge.player.command("get_property", "pause"))
            self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Paused")
            self.assertFalse(play.done())
        finally:
            self.server.stream_gate.set()
        await play
        self.assertTrue(self.bridge.loaded)
        self.assertTrue(await self.bridge.player.command("get_property", "pause"))
        self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Paused")

    async def test_stop_before_mpv_loads_stream_and_play_another_track(self):
        play = await self.start_delayed_stream()
        try:
            await asyncio.wait_for(self.bridge.dispatch("transport", {"action": "stop"}), 1)
            with self.assertRaisesRegex(Error, "superseded"):
                await asyncio.wait_for(play, 1)
            self.assertEqual(self.bridge.snapshot()["playbackStatus"], "Stopped")
            await asyncio.wait_for(self.bridge.dispatch("play", {"trackId": SONG2}), 2)
        finally:
            self.server.stream_gate.set()
        await self.until(lambda: self.bridge.position > 0.1)
        self.assertEqual(self.bridge.current["trackId"], SONG2)
        self.assertTrue(self.bridge.playing)
        self.assertEqual(self.bridge.error, "")

    async def test_duplicate_queue_occurrences_move_remove_and_play(self):
        await self.bridge.dispatch("play", {"playlistId": "playlist:pl1"})
        await self.bridge.dispatch("queue.jump", {"index": 1})
        await self.bridge.dispatch("queue.move", {"from": 0, "to": 2})
        self.assertEqual(self.bridge.index, 0)
        self.assertEqual(self.bridge.current["trackId"], SONG)
        await self.bridge.dispatch("queue.remove", {"index": 2})
        self.assertEqual(len(self.bridge.items), 2)
        with self.assertRaisesRegex(Error, "playing"):
            await self.bridge.dispatch("queue.remove", {"index": 0})
        await self.bridge.dispatch("transport", {"action": "next"})
        self.assertEqual(self.bridge.current["trackId"], SONG2)

    async def test_queue_add_empty_then_play_and_like(self):
        await self.bridge.dispatch("queue.add", {"trackIds": [SONG], "next": True})
        await self.bridge.dispatch("transport", {"action": "play"})
        self.assertEqual(self.bridge.current["trackId"], SONG)
        await self.bridge.dispatch("like", {"trackId": SONG, "status": "INDIFFERENT"})
        self.assertEqual(self.bridge.current["like"], "INDIFFERENT")
        self.assertTrue(any(ep == "unstar" for ep, _ in self.server.calls))

    async def test_queue_recent_album_preserves_playback_and_track_order(self):
        await self.bridge.dispatch("play", {"playlistId": "album:al1"})
        page = await self.bridge.dispatch("library", {"section": "newest"})
        album = page["sections"][0]["items"][0]["playlistId"]
        for play_next in (False, True):
            await self.bridge.dispatch("queue.add", {"playlistId": album, "next": play_next})
        self.assertEqual([t["trackId"] for t in self.bridge.items],
                         [SONG, SONG, SONG2, SONG2, SONG, SONG2])
        self.assertEqual(self.bridge.index, 0)
        self.assertTrue(self.bridge.playing)
        with patch("backend.bridge.MAX_QUEUE", len(self.bridge.items) + 1):
            with self.assertRaisesRegex(Error, "queue-too-large"):
                await self.bridge.dispatch("queue.add", {"playlistId": album})
        self.assertEqual(len(self.bridge.items), 6)

    async def test_eof_advances_and_repeat_one_reloads(self):
        self.server.audio = wav_data(0.4)
        await self.bridge.dispatch("play", {"playlistId": "album:al1"})
        await self.until(lambda: self.bridge.index == 1)
        await self.until(lambda: not self.bridge.loaded)
        await self.bridge.dispatch("repeat", {"mode": "ONE"})
        await self.bridge.dispatch("play", {"trackId": SONG})
        epoch = self.bridge.epoch
        await self.until(lambda: self.bridge.epoch > epoch and self.bridge.loaded)
        self.assertEqual(self.bridge.index, 0)
        self.assertTrue(self.bridge.loaded)

    async def test_pause_at_eof_survives_advance_and_repeat(self):
        self.server.audio = wav_data(0.7)
        eof = asyncio.Event()
        bridge = self.bridge

        def observe(message):
            bridge.player_event(message)
            if message.get("event") == "end-file" and message.get("reason") == "eof":
                eof.set()

        bridge.player.on_event = observe
        for repeat, action, next_index in (("NONE", "pause", 1), ("ONE", "toggle", 0)):
            with self.subTest(repeat=repeat, action=action):
                await bridge.dispatch("repeat", {"mode": repeat})
                await bridge.dispatch("play", {"playlistId": "album:al1"})
                epoch = bridge.epoch
                eof.clear()
                async with bridge.lock:
                    pause = asyncio.create_task(bridge.dispatch("transport", {"action": action}))
                    # Queue the control first, then let a real EOF arrive before it runs.
                    await asyncio.sleep(0)
                    await asyncio.wait_for(eof.wait(), 4)
                await pause
                await self.until(lambda: bridge.epoch > epoch and bridge.loaded)
                self.assertEqual(bridge.index, next_index)
                self.assertTrue(await bridge.player.command("get_property", "pause"))
                self.assertEqual(bridge.snapshot()["playbackStatus"], "Paused")
                await bridge.dispatch("transport", {"action": "play"})
                self.assertFalse(await bridge.player.command("get_property", "pause"))

    async def test_player_exit_stops_pending_artwork_load(self):
        bridge = self.bridge
        await bridge.dispatch("play", {"playlistId": "album:al1"})
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_cover(ident):
            entered.set()
            await release.wait()
            return ""

        bridge.items[1]["thumb"] = ""
        bridge.api.cover = delayed_cover
        jump = asyncio.create_task(bridge.dispatch("queue.jump", {"index": 1}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            old_writer = bridge.player.writer
            bridge.player.process.terminate()
            await self.until(lambda: bridge.status == "stopped")
            state = await bridge.dispatch("state", {})
            self.assertEqual(state["player"]["playbackStatus"], "Stopped")
            self.assertFalse(state["player"]["buffering"])
            self.assertEqual(bridge.error, "player-closed")
            self.assertTrue(old_writer.is_closing())
            with self.assertRaisesRegex(Error, "player-closed"):
                await asyncio.wait_for(jump, 1)
            self.assertFalse(json.loads(bridge.state_path.read_text())["playing"])
        finally:
            release.set()
            await asyncio.gather(jump, return_exceptions=True)
        await bridge.dispatch("engine.start", {})
        self.assertEqual(bridge.snapshot()["playbackStatus"], "Paused")
        self.assertTrue(await bridge.player.command("get_property", "pause"))
        await bridge.dispatch("transport", {"action": "play"})
        await self.until(lambda: bridge.position > 0.1)
        self.assertEqual(bridge.index, 1)

    async def test_session_restore_and_credentials_permissions(self):
        await self.bridge.dispatch("play", {"playlistId": "playlist:pl1"})
        await self.bridge.dispatch("queue.jump", {"index": 1})
        await self.bridge.dispatch("transport", {"action": "pause"})
        await self.bridge.dispatch("seek", {"seconds": 2})
        await self.until(lambda: abs(self.bridge.position - 2) < 0.2)
        await self.bridge.stop()
        other = Bridge(runtime=self.root / "run2", config=self.root / "connection.json", state=self.root / "session.json", cache=self.root / "cache", player_factory=lambda cb: Player(cb, extra_args=("--ao=null",)))
        try:
            await other.start()
            await self.until(lambda: abs(other.position - 2) < 0.2)
            self.assertEqual(other.index, 1)
            self.assertFalse(other.playing)
            self.assertEqual(len(other.items), 3)
            self.assertEqual((self.root / "connection.json").stat().st_mode & 0o777, 0o600)
            self.assertNotIn("test password", (self.root / "connection.json").read_text())
            self.assertNotIn(self.bridge.api.config["token"], (self.root / "session.json").read_text())
        finally:
            await other.stop()
            await asyncio.gather(*other.tasks, return_exceptions=True)

    async def test_repeated_engine_stop_preserves_playing_session(self):
        bridge = self.bridge
        await bridge.dispatch("play", {"trackId": SONG})
        for _ in range(2):
            await bridge.dispatch("engine.stop", {})
            self.assertTrue(json.loads(bridge.state_path.read_text())["playing"])
        await bridge.dispatch("engine.restart", {})
        self.assertTrue(bridge.playing)
        self.assertFalse(await bridge.player.command("get_property", "pause"))

    async def test_seek_targets_new_track_during_queue_jump(self):
        bridge = self.bridge
        await bridge.dispatch("play", {"playlistId": "album:al1"})
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_cover(ident):
            entered.set()
            await release.wait()
            return ""

        bridge.items[1]["thumb"] = ""
        bridge.api.cover = slow_cover
        jump = asyncio.create_task(bridge.dispatch("queue.jump", {"index": 1}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            seek = asyncio.create_task(bridge.dispatch("seek", {"seconds": 4}))
            await bridge.dispatch("transport", {"action": "pause"})
            self.assertTrue(await bridge.player.command("get_property", "idle-active"))
        finally:
            release.set()
            await jump
        await seek
        self.assertEqual(bridge.current["trackId"], SONG2)
        self.assertAlmostEqual(await bridge.player.command("get_property", "time-pos"), 4, delta=0.2)

    async def test_stopping_slow_stream_discards_its_waiting_seek(self):
        bridge = self.bridge
        play = await self.start_delayed_stream()
        seek = asyncio.create_task(bridge.dispatch("seek", {"seconds": 6}))
        await asyncio.sleep(0)
        try:
            self.assertFalse(seek.done())
            await asyncio.wait_for(bridge.dispatch("transport", {"action": "stop"}), 1)
            for pending in (play, seek):
                with self.assertRaisesRegex(Error, "superseded"):
                    await asyncio.wait_for(pending, 1)
            await bridge.dispatch("play", {"trackId": SONG2})
            self.assertLess(await bridge.player.command("get_property", "time-pos"), 1)
        finally:
            self.server.stream_gate.set()
            await asyncio.gather(play, seek, return_exceptions=True)

    async def test_failed_credentials_write_preserves_playback(self):
        bridge = self.bridge
        await bridge.dispatch("play", {"trackId": SONG})
        original = bridge.config_path.read_bytes()
        process = bridge.player.process
        with patch.object(Path, "replace", autospec=True, side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Error, "connection-save-failed"):
                await bridge.dispatch("connection.save", {
                    "url": self.server.url, "username": "test", "password": "test password"})
        self.assertEqual(bridge.config_path.read_bytes(), original)
        self.assertIsNone(process.returncode)
        self.assertTrue(bridge.playing)

    async def test_failed_account_change_preserves_existing_connection(self):
        with self.assertRaisesRegex(Error, "auth-failed"):
            await self.bridge.dispatch("connection.save", {"url": self.server.url, "username": "test", "password": "wrong"})
        self.assertTrue(self.bridge.account["signedIn"])
        await self.bridge.dispatch("signout", {})
        self.assertIsNone(self.bridge.api)
        self.assertFalse((self.root / "connection.json").exists())
        self.assertFalse((self.root / "session.json").exists())

    async def test_radio_fallback_and_playlist_edits(self):
        await self.bridge.dispatch("radio", {"trackId": SONG})
        self.assertEqual([i["trackId"] for i in self.bridge.items], [SONG, SONG2])
        created = await self.bridge.dispatch("playlist.create", {"title": "New", "trackIds": [SONG]})
        self.assertEqual(created["playlistId"], "playlist:pl1")
        await self.bridge.dispatch("playlist.add", {"playlistId": "playlist:pl1", "trackId": SONG2})
        query = next(q for ep, q in self.server.calls if ep == "updatePlaylist")
        self.assertEqual(query["songIdToAdd"], [SONG2])

    async def test_invalid_controls_do_not_mutate_queue(self):
        for op, args in (("volume", {"level": float("nan")}), ("repeat", {"mode": "BAD"}), ("queue.add", {"trackIds": []}), ("queue.jump", {"index": -1}), ("eq.set", {"bands": [0]})):
            with self.subTest(op=op), self.assertRaises(Error): await self.bridge.dispatch(op, args)
        self.assertEqual(self.bridge.items, [])

    async def test_socket_contract_and_malformed_input(self):
        sock = self.root / "bridge.sock"
        server = await asyncio.start_unix_server(self.bridge.client, path=sock)
        reader, writer = await asyncio.open_unix_connection(sock)
        try:
            writer.write(b'bad json\n{"id":1,"op":"hello"}\n{"id":2,"op":"ui.attach"}\n')
            replies = {}
            async with asyncio.timeout(3):
                while 2 not in replies or 1 not in replies or None not in replies:
                    msg = json.loads(await reader.readline())
                    if "id" in msg: replies[msg["id"]] = msg
            self.assertEqual(replies[None]["error"], "bad-json")
            self.assertTrue(replies[1]["data"]["account"]["signedIn"])
            self.assertNotIn(self.bridge.api.config["token"], json.dumps(replies))
            self.assertTrue(self.bridge.ui)
        finally:
            writer.close(); await writer.wait_closed()
            server.close(); await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
