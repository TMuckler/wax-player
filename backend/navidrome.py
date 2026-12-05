"""Navidrome/OpenSubsonic client. No credentials are exposed in UI models."""
import asyncio
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile
import time
import urllib.parse


class Error(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def text(value, maximum=512):
    if not isinstance(value, str) or not value or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise Error("bad-args")
    return value


def base_url(value):
    value = text(value, 2048).strip().rstrip("/")
    try:
        p = urllib.parse.urlsplit(value)
        if p.scheme not in ("https", "http") or not p.hostname or p.username is not None or p.password is not None or p.query or p.fragment:
            raise Error("bad-server-url")
        p.port
    except ValueError:
        raise Error("bad-server-url") from None
    if p.scheme == "http":
        # Numeric loopback only: LAN addresses still cross the network, and
        # hostnames can resolve somewhere else. Never send tokens to those.
        try:
            address = ipaddress.ip_address(p.hostname)
            loopback = address.is_loopback and (address.version == 4 or address == ipaddress.IPv6Address("::1"))
        except ValueError:
            loopback = False
        if not loopback or "%" in p.hostname:
            raise Error("https-required")
    return value


def private_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def credentials(url, username, password):
    salt = secrets.token_hex(16)
    return {"url": base_url(url), "username": text(username), "salt": salt,
            "token": hashlib.md5((text(password, 4096) + salt).encode()).hexdigest()}


@contextlib.contextmanager
def cache_directory(name, parent=None, create=False):
    if create:
        if parent is None:
            Path(name).parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def trim_cache(root, keep):
    # Pin both directory levels so replacement links cannot redirect cleanup.
    with contextlib.suppress(FileNotFoundError, NotADirectoryError), cache_directory(root) as cache:
        images = []
        for account in os.listdir(cache):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError), cache_directory(account, cache) as folder:
                for name in os.listdir(folder):
                    if name.endswith(".img"):
                        with contextlib.suppress(FileNotFoundError):
                            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode):
                                images.append((info.st_mtime_ns, account, name))
        for _, account, name in sorted(images)[:max(0, len(images) - keep)]:
            with contextlib.suppress(FileNotFoundError, NotADirectoryError), cache_directory(account, cache) as folder:
                os.unlink(name, dir_fd=folder)


REQUEST_TIMEOUT = 15
REQUEST_LIMIT = 6
API_BYTES = 32 * 1024 * 1024
ART_BYTES = 8 * 1024 * 1024


class Client:
    def __init__(self, config, cache, slots=None):
        self.config = dict(config)
        self.config["url"] = base_url(config["url"])
        self.direct_http = urllib.parse.urlsplit(self.config["url"]).scheme == "http"
        for key in ("username", "salt", "token"):
            text(config[key])
        self.cache = Path(cache) / hashlib.sha256((config["url"] + "\0" + config["username"]).encode()).hexdigest()[:20]
        self.slots = slots if slots is not None else asyncio.Semaphore(REQUEST_LIMIT)
        self.art_tasks = {}

    def url(self, endpoint, **params):
        q = dict(u=self.config["username"], t=self.config["token"], s=self.config["salt"],
                 v="1.16.1", c="wax-player", f="json")
        q.update(params)
        return self.config["url"] + "/rest/" + endpoint + ".view?" + urllib.parse.urlencode(q, doseq=True)

    def _get(self, endpoint, params, binary, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Error("timeout")
        limit = ART_BYTES if binary else API_BYTES
        # The URL (including the token) goes through stdin. curl's total timer
        # covers DNS, headers and the body, including a continuously slow peer.
        command = ["/usr/bin/curl", "--disable", "--silent", "--globoff", "--proto", "=http,https",
                   "--max-time", str(remaining), "--max-filesize", str(limit),
                   "--user-agent", "Wax-Player/2", "--write-out", "%{stderr}%{http_code} %{content_type}",
                   "--variable", "wax_url@-", "--expand-url", "{{wax_url}}"]
        if self.direct_http:
            command.extend(["--noproxy", "*"])
        try:
            result = subprocess.run(command, input=self.url(endpoint, **params).encode(),
                                   capture_output=True, timeout=remaining)
            if result.returncode == 28:
                raise Error("timeout")
            if result.returncode == 63:
                raise Error("response-too-large")
            if result.returncode:
                raise Error("server-unreachable")
            status, _, mime = result.stderr.partition(b" ")
            status = int(status)
            if 300 <= status < 400:
                raise Error("server-redirect")
            if status in (401, 403):
                raise Error("auth-failed")
            if not 200 <= status < 300:
                raise Error("http-" + str(status))
            if binary:
                if not mime.lower().startswith(b"image/"):
                    raise Error("art-failed")
                return result.stdout
            response = json.loads(result.stdout)["subsonic-response"]
            if response.get("status") != "ok":
                code = response.get("error", {}).get("code")
                raise Error({40: "auth-failed", 41: "auth-failed", 50: "forbidden", 70: "not-found"}.get(code, "api-error"))
            return response
        except subprocess.TimeoutExpired:
            # subprocess.run kills and reaps the transfer before returning.
            raise Error("timeout") from None
        except OSError:
            raise Error("server-unreachable") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Error("invalid-response") from None

    async def transfer(self, endpoint, params, binary=False):
        deadline = time.monotonic() + REQUEST_TIMEOUT
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await self.slots.acquire()
                try:
                    worker = asyncio.get_running_loop().run_in_executor(
                        None, self._get, endpoint, params, binary, deadline)
                except BaseException:
                    self.slots.release()
                    raise

                def finished(future):
                    self.slots.release()
                    if not future.cancelled():
                        future.exception()  # Retrieve errors even after caller cancellation.

                worker.add_done_callback(finished)
                await asyncio.wait((worker,))  # Caller cancellation leaves the worker and its slot intact.
                return worker.result()
        except TimeoutError:
            raise Error("timeout") from None

    async def request(self, endpoint, **params):
        return await self.transfer(endpoint, params)

    async def fetch_cover(self, path, cover_id):
        try:
            with cache_directory(self.cache.parent, create=True) as cache, cache_directory(self.cache.name, cache, create=True) as folder:
                with contextlib.suppress(FileNotFoundError):
                    if stat.S_ISREG(os.stat(path.name, dir_fd=folder, follow_symlinks=False).st_mode):
                        return path.as_uri()
            data = await self.transfer("getCoverArt", {"id": cover_id, "size": 320}, binary=True)
            # Open fresh directory handles after the network wait. Never publish
            # partial bytes, even if multiple clients share the same cache.
            with cache_directory(self.cache.parent) as cache, cache_directory(self.cache.name, cache) as folder:
                tmp = secrets.token_hex(16) + ".tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
                try:
                    with os.fdopen(fd, "wb") as output:
                        output.write(data)
                    os.replace(tmp, path.name, src_dir_fd=folder, dst_dir_fd=folder)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(tmp, dir_fd=folder)
            return path.as_uri()
        except (Error, OSError, ValueError):
            return ""

    async def cover(self, cover_id):
        if not cover_id:
            return ""
        key = hashlib.sha256(str(cover_id).encode()).hexdigest()
        if key not in self.art_tasks:
            task = asyncio.create_task(self.fetch_cover(self.cache / (key + ".img"), cover_id))
            self.art_tasks[key] = (task, 0)
        task, waiters = self.art_tasks[key]
        self.art_tasks[key] = (task, waiters + 1)
        try:
            return await asyncio.shield(task)
        finally:
            _, waiters = self.art_tasks[key]
            if waiters == 1:
                del self.art_tasks[key]
                task.cancel()
            else:
                self.art_tasks[key] = (task, waiters - 1)

    async def item(self, raw, kind="song", art=True):
        ident = str(raw["id"])
        artists = [{"id": "artist:" + str(a["id"]), "name": a.get("name", "")} for a in raw.get("artists", []) if a.get("id")]
        if not artists and raw.get("artist"):
            artists = [{"id": "artist:" + str(raw["artistId"]) if raw.get("artistId") else "", "name": raw["artist"]}]
        item = {"kind": kind, "title": raw.get("title") or raw.get("name") or "Untitled", "artists": artists,
                "coverId": raw.get("coverArt", ""), "thumb": await self.cover(raw.get("coverArt")) if art else "",
                "subtitle": raw.get("artist", "")}
        if kind == "song":
            item.update(trackId=ident, duration=raw.get("duration", 0), like="LIKE" if raw.get("starred") else "INDIFFERENT",
                        album={"id": "album:" + str(raw["albumId"]) if raw.get("albumId") else "", "name": raw.get("album", "")})
        else:
            item["browseId"] = kind + ":" + ident
            if kind in ("album", "playlist"):
                item["playlistId"] = item["browseId"]
        return item

    async def items(self, rows, kind="song", art=True):
        return await asyncio.gather(*(self.item(r, kind, art) for r in rows))

    async def song(self, ident):
        return await self.item((await self.request("getSong", id=text(ident)))["song"])

    async def search(self, query, group="", offset=0):
        size = 50
        result = (await self.request("search3", query=query, songCount=size, albumCount=size, artistCount=size,
                                     songOffset=offset, albumOffset=offset, artistOffset=offset)).get("searchResult3", {})
        out = {}
        for plural, singular in (("songs", "song"), ("albums", "album"), ("artists", "artist")):
            rows = result.get(singular, [])
            out[plural] = await self.items(rows, singular, art=False)
        if group in ("", "playlists"):
            rows = (await self.request("getPlaylists")).get("playlists", {}).get("playlist", [])
            matches = [r for r in rows if query.casefold() in r.get("name", "").casefold()]
            out["playlists"] = await self.items(matches[offset:offset + size], "playlist", art=False)
        out["continuation"] = str(offset + size) if group and len(out.get(group, [])) == size else ""
        return out

    async def browse(self, ident, offset=0):
        kind, sep, key = text(ident).partition(":")
        if not sep:
            raise Error("bad-args")
        if kind in ("album", "playlist"):
            raw = (await self.request("getAlbum" if kind == "album" else "getPlaylist", id=key))[kind]
            result = await self.item(raw, kind)
            rows = raw.get("song" if kind == "album" else "entry", [])
            result.update(tracks=await self.items(rows, art=False), subtitle=str(len(rows)) + " songs")
            return result
        if kind == "artist":
            raw = (await self.request("getArtist", id=key))["artist"]
            result = await self.item(raw, kind)
            result.update(sections=[{"title": "Albums", "items": await self.items(raw.get("album", []), "album", art=False)}],
                          shuffle={"playlistId": ident}, radio={"playlistId": ident})
            return result
        if kind == "albums" and key in ("newest", "recent", "random", "alphabeticalByName"):
            rows = (await self.request("getAlbumList2", type=key, size=100, offset=offset)).get("albumList2", {}).get("album", [])
            return {"kind": "collection", "title": "Recently Added" if key == "newest" else "Albums",
                    "sections": [{"items": await self.items(rows, "album", art=False)}],
                    "continuation": str(offset + 100) if len(rows) == 100 else ""}
        raise Error("not-found")

    async def home(self):
        sections = []
        for title, kind in (("Recently added", "newest"), ("Recently played", "recent"), ("Random albums", "random")):
            rows = (await self.request("getAlbumList2", type=kind, size=8)).get("albumList2", {}).get("album", [])
            sections.append({"title": title, "items": await self.items(rows, "album"),
                             "more": {"browseId": "albums:" + kind} if kind != "random" else None})
        return {"sections": sections}

    async def library(self, section):
        if section == "songs":
            rows = (await self.request("getStarred2")).get("starred2", {}).get("song", [])
            return {"tracks": await self.items(rows, art=False)}
        if section in ("albums", "newest"):
            ident = "albums:newest" if section == "newest" else "albums:alphabeticalByName"
            result = await self.browse(ident)
            if section == "albums" or result["continuation"]:
                result["sections"][0].update(title=result["title"], more={"browseId": ident})
            return result
        if section == "artists":
            groups = (await self.request("getArtists")).get("artists", {}).get("index", [])
            rows = [a for g in groups for a in g.get("artist", [])]
            return {"sections": [{"items": await self.items(rows, "artist", art=False)}]}
        if section == "playlists":
            rows = (await self.request("getPlaylists")).get("playlists", {}).get("playlist", [])
            return {"sections": [{"items": await self.items(rows, "playlist", art=False)}]}
        raise Error("bad-args")

    async def playlist_tracks(self, ident):
        page = await self.browse(ident)
        if page["kind"] == "artist":
            tracks = []
            for album in page["sections"][0]["items"]:
                tracks.extend((await self.browse(album["browseId"]))["tracks"])
            return tracks
        return page.get("tracks", [])

    async def lyrics(self, ident):
        try:
            result = await self.request("getLyricsBySongId", id=ident)
            versions = result.get("lyricsList", {}).get("structuredLyrics", [])
            if versions:
                lyric = next((v for v in versions if v.get("synced")), versions[0])
                lines = lyric.get("line", [])
                if lyric.get("synced"):
                    offset = lyric.get("offset", 0)
                    return {"kind": "timed", "lines": sorted([{"t": max(0, r.get("start", 0) - offset), "text": r.get("value", "")} for r in lines], key=lambda r: r["t"]), "source": "Library"}
                return {"kind": "plain", "text": "\n".join(r.get("value", "") for r in lines), "source": "Library"}
        except Error as e:
            if e.code not in ("api-error", "http-404", "not-found"):
                raise
        song = await self.song(ident)
        result = (await self.request("getLyrics", artist=", ".join(a["name"] for a in song["artists"]), title=song["title"])).get("lyrics", {})
        value = result.get("value", "")
        return {"kind": "plain" if value else "none", "text": value, "lines": [], "source": "Library" if value else ""}
