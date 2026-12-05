"""Event-driven mpv child with a private inherited IPC socket, no window."""
import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
from .navidrome import Error


def check_stream_transport(executable):
    # mpv silently ignores unrecognized stream AVOptions. Check the runtime
    # libavformat reported by this mpv, including a build/runtime mismatch.
    try:
        result = subprocess.run([executable, "--no-config", "--version"], capture_output=True, timeout=5)
    except OSError:
        raise Error("mpv-missing") from None
    except subprocess.TimeoutExpired:
        raise Error("mpv-redirect-support") from None
    match = re.search(rb"^[ \t]*libavformat[ \t]+(\d+\.\d+\.\d+)(?: \(runtime (\d+\.\d+\.\d+)\))?[ \t]*$",
                      result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise Error("mpv-redirect-support")
    runtime = match[2] or match[1]
    if tuple(map(int, runtime.split(b"."))) < (62, 12, 100):  # FFmpeg 8.1
        raise Error("mpv-redirect-support")


class Player:
    def __init__(self, on_event, executable="/usr/bin/mpv", extra_args=()):
        self.on_event = on_event
        self.executable = executable
        self.extra_args = extra_args
        self.process = None
        self.writer = None
        self.pending = {}
        self.serial = 0
        self.reader_task = None
        self.closing = False
        self.loading = None
        self.entry_id = None

    async def start(self, *, direct_http=False):
        if self.process is not None:
            if self.process.returncode is None and self.reader_task and not self.reader_task.done():
                return
            await self.stop()
        await asyncio.to_thread(check_stream_transport, self.executable)
        self.closing = False
        # mpv/FFmpeg fetch the stream independently of the API client.
        env = None
        if direct_http:
            env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        parent, child = socket.socketpair()
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.executable, "--no-config", "--no-terminal", "--idle=yes", "--vid=no", "--audio-display=no",
                "--input-default-bindings=no", "--input-vo-keyboard=no", "--ytdl=no", "--network-timeout=15", "--tls-verify=yes",
                "--stream-lavf-o=max_redirects=0", "--demuxer-lavf-o=max_redirects=0", "--access-references=no",
                "--input-ipc-client=fd://" + str(child.fileno()), *self.extra_args,
                env=env, pass_fds=(child.fileno(),), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            parent.close()
            raise Error("mpv-missing") from None
        finally:
            child.close()
        reader, self.writer = await asyncio.open_connection(sock=parent, limit=1 << 20)
        self.reader_task = asyncio.create_task(self.read(reader))
        for i, prop in enumerate(("time-pos", "duration", "pause", "volume", "mute", "paused-for-cache", "idle-active")):
            await self.command("observe_property", i, prop)

    async def read(self, reader):
        try:
            while line := await reader.readline():
                msg = json.loads(line)
                future = self.pending.pop(msg.get("request_id"), None)
                if future and not future.done():
                    if msg.get("error") == "success":
                        future.set_result(msg.get("data"))
                    else:
                        future.set_exception(Error("playback-error"))
                elif "event" in msg:
                    event = msg["event"]
                    if event == "start-file":
                        self.entry_id = msg.get("playlist_entry_id")
                    elif self.loading is not None:
                        if event == "file-loaded":
                            self.loading.put_nowait((self.entry_id, None))
                        elif event == "end-file":
                            self.loading.put_nowait((msg.get("playlist_entry_id"), "playback-error"))
                    self.on_event(msg)
        except (OSError, ValueError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(Error("player-closed"))
            self.pending.clear()
            if self.loading is not None:
                self.loading.put_nowait((None, "player-closed"))
            if self.writer:
                self.writer.close()
            if not self.closing:
                self.on_event({"event": "disconnected"})

    async def command(self, *args):
        if not self.writer or self.writer.is_closing():
            raise Error("player-closed")
        self.serial += 1
        ident = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            self.writer.write((json.dumps({"command": args, "request_id": ident}) + "\n").encode())
            await self.writer.drain()
            return await asyncio.wait_for(future, 8)
        except (ConnectionError, TimeoutError):
            raise Error("playback-error") from None
        finally:
            self.pending.pop(ident, None)

    async def load(self, url, position=0):
        events = asyncio.Queue()
        self.loading = events
        try:
            reply = await self.command("loadfile", "lavf://" + url, "replace", -1, {"start": str(position)})
            # Older mpv releases return no entry ID from loadfile.
            ident = reply.get("playlist_entry_id") if isinstance(reply, dict) else None
            if ident is None:
                ident = await self.command("get_property", "playlist/0/id")
            async with asyncio.timeout(20):
                while True:
                    entry, error = await events.get()
                    if error == "player-closed" or entry == ident:
                        if error:
                            raise Error(error)
                        return
        except TimeoutError:
            raise Error("playback-error") from None
        finally:
            if self.loading is events:
                self.loading = None

    async def stop(self):
        self.closing = True
        # Closing the inherited IPC connection also tells mpv to exit.
        if self.writer:
            self.writer.close()
            with contextlib.suppress(OSError):
                await self.writer.wait_closed()
        if self.process and self.process.returncode is None:
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        if self.reader_task:
            await self.reader_task
        self.writer = None
        self.reader_task = None
        self.process = None
