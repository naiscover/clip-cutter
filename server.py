"""Clip Cutter: a small local server that cuts clips out of YouTube videos.

Only the chosen section is fetched. ffmpeg seeks straight to it on YouTube's side.
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import yt_dlp

ROOT = Path(__file__).resolve().parent
CLIPS = ROOT / "clips"
PORT = int(os.environ.get("CLIP_CUTTER_PORT", 5178))
MAX_CUTS = 20
GIF_MAX_SECONDS = 60
GIF_WIDTHS = (320, 480, 640, 800)
GIF_FPS = (10, 15, 20, 25)
SPEEDS = (0.5, 0.75, 1, 1.25, 1.5, 2)
AUDIO_ARGS = ["-c:a", "aac", "-b:a", "160k"]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

videos = {}  # video id -> (time fetched, yt-dlp info)
jobs = {}
encoding = threading.Semaphore(2)


class UserError(Exception):
    """A problem worth showing to the person using the page."""


class Cancelled(Exception):
    pass


# ---------- YouTube ----------

def video_id(url):
    url = str(url).strip()
    if re.fullmatch(r"[\w-]{11}", url):
        return url
    parts = urlparse(url if "://" in url else "https://" + url)
    host = (parts.hostname or "").removeprefix("www.").removeprefix("m.").removeprefix("music.")
    found = ""
    if host == "youtu.be":
        found = parts.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        found = parse_qs(parts.query).get("v", [""])[0]
        path = re.match(r"/(?:shorts|live|embed)/([\w-]+)", parts.path)
        if path:
            found = path[1]
    if not re.fullmatch(r"[\w-]{11}", found):
        raise UserError("That doesn't look like a YouTube video link.")
    return found


def get_video(vid):
    cached = videos.get(vid)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    options = {"quiet": True, "no_warnings": True, "noplaylist": True,
               "js_runtimes": {"node": {}, "deno": {}}}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    except yt_dlp.utils.DownloadError as error:
        reason = re.sub(r"\x1b\[[\d;]*m|^ERROR: |\[youtube\] \S+: ", "", str(error))
        raise UserError("YouTube wouldn't open that video. " + reason[:300])
    if info.get("is_live") or not info.get("duration"):
        raise UserError("Live streams can't be cut until they have finished.")
    videos[vid] = (time.time(), info)
    return info


def picture_formats(info):
    """The best stream for each picture size, preferring codecs that decode quickly."""
    best = {}
    for f in info["formats"]:
        if f.get("vcodec") in (None, "none") or not f.get("height") or not f.get("width"):
            continue
        if f.get("has_drm") or f.get("dynamic_range") not in (None, "SDR"):
            continue
        codec = f["vcodec"]
        rank = (f.get("fps") or 0,
                f.get("acodec") in (None, "none"),
                f.get("protocol") == "https",
                3 if codec.startswith("avc") else 2 if codec.startswith("vp") else 1)
        size = min(f["width"], f["height"])
        if size not in best or rank > best[size][0]:
            best[size] = (rank, f)
    return {size: best[size][1] for size in sorted(best, reverse=True)}


def sound_format(info):
    choices = [f for f in info["formats"]
               if f.get("acodec") not in (None, "none") and f.get("url") and not f.get("has_drm")]
    if not choices:
        return None
    return max(choices, key=lambda f: (
        f.get("language_preference") or -1,          # the original language, not a dub
        f.get("vcodec") in (None, "none"),
        "drc" not in f["format_id"],
        f["acodec"].startswith(("opus", "mp4a")),
        f.get("protocol") == "https",
        (f.get("audio_channels") or 2) <= 2,
        f.get("abr") or 0))


def describe(info):
    return {
        "id": info["id"], "title": info["title"], "channel": info.get("uploader") or "",
        "duration": info["duration"], "thumbnail": info.get("thumbnail"),
        "qualities": [{"size": size, "fps": round(f.get("fps") or 0)}
                      for size, f in picture_formats(info).items()],
        "hasAudio": sound_format(info) is not None,
        "chapters": [{"title": c["title"], "start": c["start_time"], "end": c["end_time"]}
                     for c in info.get("chapters") or []],
    }


# ---------- Checking a request ----------

def pick(value, allowed, name):
    if isinstance(value, bool) or value not in allowed:
        raise UserError(f"Unknown {name}.")
    return value


def read_request(data):
    info = get_video(video_id(data.get("id", "")))
    cuts = data.get("cuts")
    if not isinstance(cuts, list) or not 1 <= len(cuts) <= MAX_CUTS:
        raise UserError(f"Pick between 1 and {MAX_CUTS} cuts.")
    clean = []
    for cut in cuts:
        try:
            start, end = float(cut["start"]), float(cut["end"])
        except (TypeError, KeyError, ValueError):
            raise UserError("One of the cuts has a time that can't be read.")
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise UserError("Each cut has to end after it starts.")
        end = min(end, info["duration"])
        if end - start < 0.1:
            raise UserError("One of the cuts is empty or past the end of the video.")
        clean.append((round(start, 3), round(end, 3)))
    limit = data.get("limitMb") or 0
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 <= limit <= 2000:
        raise UserError("The size limit has to be between 1 and 2000 MB.")
    if 0 < limit < 1:
        raise UserError("The size limit has to be at least 1 MB.")
    options = {
        "cuts": clean,
        "format": pick(data.get("format"), ("mp4", "gif", "mp3"), "format"),
        "join": bool(data.get("join")) and len(clean) > 1,
        "mute": bool(data.get("mute")),
        "speed": pick(data.get("speed", 1), SPEEDS, "speed"),
        "shape": pick(data.get("shape", "original"), ("original", "vertical", "square"), "shape"),
        "caption": str(data.get("caption") or "").strip()[:120],
        "limit": limit,
        "gifWidth": pick(data.get("gifWidth", 480), GIF_WIDTHS, "GIF size"),
        "gifFps": pick(data.get("gifFps", 15), GIF_FPS, "GIF frame rate"),
    }
    sizes = list(picture_formats(info))
    if options["format"] != "mp3" and not sizes:
        raise UserError("This video has no picture to cut.")
    if options["format"] == "mp4":
        options["quality"] = pick(data.get("quality"), sizes, "quality")
    if options["format"] == "gif":
        lengths = [(e - s) / options["speed"] for s, e in clean]
        if (sum(lengths) if options["join"] else max(lengths)) > GIF_MAX_SECONDS + 0.01:
            raise UserError(f"GIFs can be up to {GIF_MAX_SECONDS} seconds. Shorten the cut or choose MP4.")
    if options["format"] == "mp3" and not sound_format(info):
        raise UserError("This video has no sound.")
    return info, options


# ---------- Cutting ----------

def shape_filter(shape):
    return {"original": [],
            "vertical": ["crop='min(iw,ih*9/16)':'min(ih,iw*16/9)'"],
            "square": ["crop='min(iw,ih)':'min(iw,ih)'"]}[shape]


def shaped_size(f, shape):
    w, h = f["width"], f["height"]
    if shape == "vertical":
        return min(w, h * 9 / 16), min(h, w * 16 / 9)
    if shape == "square":
        return min(w, h), min(w, h)
    return w, h


def gif_source(info, options):
    """The smallest stream that still fills the GIF, so less has to be fetched."""
    formats = list(picture_formats(info).values())
    big_enough = [f for f in formats if shaped_size(f, options["shape"])[0] >= options["gifWidth"]]
    return big_enough[-1] if big_enough else formats[0]


def wrap(text, width):
    lines = [""]
    for word in text.split():
        if lines[-1] and len(lines[-1]) + len(word) + 1 > width:
            lines.append(word)
        else:
            lines[-1] = (lines[-1] + " " + word).strip()
    return lines


def caption_filters(job, picture, options):
    """One drawtext per line. The text goes through files so nothing needs escaping."""
    if not options["caption"]:
        return []
    w, h = shaped_size(picture, options["shape"])
    out_w = options["gifWidth"] if options["format"] == "gif" else w
    out_h = h * out_w / w
    size = max(14, round(min(out_w, out_h) / 13))
    lines = wrap(options["caption"], max(8, int(out_w * 0.92 / (size * 0.56))))
    font = "C\\:/Windows/Fonts/arialbd.ttf" if sys.platform == "win32" else ""
    filters = []
    for n, line in enumerate(lines):
        (job["dir"] / f"caption{n}.txt").write_text(line, encoding="utf-8")
        up = round(size * (0.8 + 1.2 * (len(lines) - n)))
        filters.append(f"drawtext=textfile=caption{n}.txt:expansion=none:fontsize={size}:fontcolor=white:"
                       f"borderw={max(2, size // 11)}:bordercolor=black:x=(w-text_w)/2:y=h-{up}"
                       + (f":fontfile='{font}'" if font else ""))
    return filters


def source_args(f, start, length):
    args = []
    if f.get("protocol") == "https":
        # Asking in chunks avoids YouTube slowing the connection down.
        args += ["-request_size", "10000000", "-reconnect", "1", "-reconnect_on_network_error", "1",
                 "-reconnect_max_retries", "5"]
    agent = (f.get("http_headers") or {}).get("User-Agent")
    if agent:
        args += ["-user_agent", agent]
    return args + ["-ss", str(start), "-t", str(length), "-i", f["url"]]


def run_ffmpeg(job, args, seconds, begin, end):
    """Run ffmpeg, moving the job's progress from begin to end (0 to 1)."""
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
               "-progress", "pipe:1", *args]
    log = job["dir"] / "ffmpeg.log"
    with open(log, "wb") as errors:
        process = subprocess.Popen(command, cwd=job["dir"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=errors, text=True,
                                   creationflags=NO_WINDOW)
        job["process"] = process
        if job["cancel"]:
            process.kill()
        for line in process.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit():
                done = min(1, max(0, int(value) / 1e6 / seconds))
                job["progress"] = max(job["progress"], begin + (end - begin) * done)
        code = process.wait()
    job["process"] = None
    if job["cancel"]:
        raise Cancelled
    if code:
        problem = log.read_text(encoding="utf-8", errors="replace")
        print(re.sub(r"https?://\S+", "<url>", problem[-1500:]), file=sys.stderr)
        if "403" in problem:
            videos.pop(job["video"], None)
            raise UserError("YouTube refused the download. Try again, and if it keeps "
                            "happening restart the app so it can update itself.")
        raise UserError("The cut failed while encoding. The details are in the server window.")


def render(job, info, options, cuts, output, begin, end):
    kind, speed = options["format"], options["speed"]
    seconds = sum(e - s for s, e in cuts) / speed
    picture = None
    if kind == "mp4":
        picture = picture_formats(info)[options["quality"]]
    elif kind == "gif":
        picture = gif_source(info, options)
    sound = None if kind == "gif" or (options["mute"] and kind == "mp4") else sound_format(info)

    inputs, graph, joined, count = [], [], "", 0
    for n, (start, stop) in enumerate(cuts):
        length = round(stop - start, 3)
        if picture:
            inputs += source_args(picture, start, length)
            steps = [*shape_filter(options["shape"]), f"setpts=PTS/{speed}"]
            if kind == "gif":
                steps += [f"fps={options['gifFps']}", f"scale={options['gifWidth']}:-2:flags=lanczos"]
            else:
                steps += [f"fps={min(60, picture.get('fps') or 30)}",
                          "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
            graph.append(f"[{count}:v:0]{','.join([*steps, 'setsar=1'])}[v{n}]")
            joined += f"[v{n}]"
            count += 1
        if sound:
            inputs += source_args(sound, start, length)
            graph.append(f"[{count}:a:0]aresample=48000:async=1:first_pts=0,"
                         f"aformat=channel_layouts=stereo,atempo={speed}[a{n}]")
            joined += f"[a{n}]"
            count += 1
    outs = ("[v]" if picture else "") + ("[a]" if sound else "")
    graph.append(f"{joined}concat=n={len(cuts)}:v={int(bool(picture))}:a={int(bool(sound))}{outs}")

    if picture:
        steps = caption_filters(job, picture, options)
        if kind == "gif":
            graph.append(f"[v]{','.join([*steps, 'split'])}[x][y];[x]palettegen=stats_mode=diff[p];"
                         "[y][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[out]")
        else:
            graph.append(f"[v]{','.join([*steps, 'format=yuv420p'])}[out]")

    args = [*inputs, "-filter_complex", ";".join(graph)]
    if picture:
        args += ["-map", "[out]"]
    if sound:
        args += ["-map", "[a]"]
    if kind == "mp4":
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                 *(AUDIO_ARGS if sound else []), "-movflags", "+faststart"]
    elif kind == "mp3":
        args += ["-c:a", "libmp3lame", "-b:a", "192k"]
    else:
        args += ["-loop", "0"]

    limit = options["limit"] * 1_000_000 if kind == "mp4" else 0
    middle = begin + (end - begin) * 0.6 if limit else end
    run_ffmpeg(job, [*args, output.name], seconds, begin, middle)
    if limit and output.stat().st_size > limit:
        shrink(job, output, limit, seconds, bool(sound), shaped_size(picture, options["shape"]),
               middle, end)


def shrink(job, output, limit, seconds, has_sound, size, begin, end):
    """Two-pass encode that lands under a file size."""
    source = output.with_name("full.mp4")
    output.replace(source)
    sound_rate = 0
    budget = limit * 8 / seconds
    if has_sound:
        sound_rate = 128_000 if budget > 1_000_000 else 64_000
    picture_rate = budget * 0.95 - sound_rate
    if picture_rate < 60_000:
        raise UserError("That cut is too long for the size limit. Raise the limit or shorten the cut.")
    # A smaller sharp picture looks better than a big blocky one.
    short = 1080 if picture_rate > 3e6 else 720 if picture_rate > 1.2e6 else 480 if picture_rate > 5e5 else 360
    factor = min(1, short / min(size))
    scale = f"scale=trunc(iw*{factor}/2)*2:trunc(ih*{factor}/2)*2"
    if picture_rate < 1.2e6:
        scale += ",fps='min(30,source_fps)'"
    half = (begin + end) / 2
    for attempt in range(3):
        shared = ["-i", source.name, "-vf", scale, "-c:v", "libx264", "-preset", "fast",
                  "-b:v", str(int(picture_rate)), "-passlogfile", "pass"]
        run_ffmpeg(job, [*shared, "-pass", "1", "-an", "-f", "null", "-"], seconds, begin, half)
        sound = ["-c:a", "aac", "-b:a", str(sound_rate)] if has_sound else ["-an"]
        run_ffmpeg(job, [*shared, "-pass", "2", *sound, "-movflags", "+faststart", output.name],
                   seconds, half, end)
        actual = output.stat().st_size
        if actual <= limit:
            return
        picture_rate *= limit / actual * 0.95
    raise UserError("Couldn't get under that size limit. Raise the limit or shorten the cut.")


def stamp(seconds):
    whole = int(seconds)
    hours, rest = divmod(whole, 3600)
    text = f"{rest // 60:02d}.{rest % 60:02d}"
    return f"{hours}.{text}" if hours else text


def file_name(info, options, cuts, number):
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", info["title"])
    title = re.sub(r"\s+", " ", title)[:70].strip(" .") or "clip"
    times = f"{len(cuts)} cuts" if len(cuts) > 1 else f"{stamp(cuts[0][0])}-{stamp(cuts[0][1])}"
    prefix = f"{number} " if number else ""
    return f"{prefix}{title} [{times}].{options['format']}"


def work(job, info, options):
    try:
        with encoding:
            if job["cancel"]:
                raise Cancelled
            job["state"] = "working"
            job["dir"].mkdir(parents=True)
            groups = [options["cuts"]] if options["join"] else [[cut] for cut in options["cuts"]]
            for n, cuts in enumerate(groups):
                name = file_name(info, options, cuts, n + 1 if len(groups) > 1 else 0)
                output = job["dir"] / f"out{n}.{options['format']}"
                render(job, info, options, cuts, output, n / len(groups), (n + 1) / len(groups))
                output.replace(job["dir"] / name)
                job["files"].append({"name": name, "bytes": (job["dir"] / name).stat().st_size,
                                     "url": f"/clips/{job['id']}/{quote(name)}"})
            job.update(state="done", progress=1)
    except Cancelled:
        job["state"] = "cancelled"
    except UserError as error:
        job.update(state="failed", error=str(error))
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        job.update(state="failed", error="Something went wrong. The details are in the server window.")
    finally:
        keep = {f["name"] for f in job["files"]}
        if job["dir"].exists():
            for path in job["dir"].iterdir():
                if path.name not in keep:
                    path.unlink(missing_ok=True)
            if not keep:
                job["dir"].rmdir()


def start_job(data):
    info, options = read_request(data)
    number = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    job = {"id": number, "video": info["id"], "state": "waiting", "progress": 0, "files": [],
           "error": None, "cancel": False, "process": None, "dir": CLIPS / number}
    jobs[number] = job
    threading.Thread(target=work, args=(job, info, options), daemon=True).start()
    return public(job)


def public(job):
    return {key: job[key] for key in ("id", "state", "progress", "files", "error")}


def cancel(job):
    job["cancel"] = True
    process = job["process"]
    if process:
        process.kill()
    return public(job)


# ---------- Web server ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self, action):
        # Refusing other host names stops websites from reaching this server through the browser.
        if self.headers.get("Host") not in (f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
            return self.reply(403, {"error": "Open this app at localhost."})
        try:
            action()
        except UserError as error:
            self.reply(400, {"error": str(error)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        self.handle_request(self.get)

    def do_POST(self):
        self.handle_request(self.post)

    def get(self):
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/")]
        if url.path == "/":
            return self.send_file(ROOT / "index.html", "text/html; charset=utf-8")
        if url.path == "/api/video":
            return self.reply(200, describe(get_video(video_id(parse_qs(url.query).get("url", [""])[0]))))
        if parts[:2] == ["api", "jobs"] and len(parts) == 3 and parts[2] in jobs:
            return self.reply(200, public(jobs[parts[2]]))
        if parts[0] == "clips" and len(parts) == 3 and parts[1] in jobs:
            job = jobs[parts[1]]
            if any(f["name"] == parts[2] for f in job["files"]):
                kind = {"mp4": "video/mp4", "gif": "image/gif", "mp3": "audio/mpeg"}[parts[2][-3:]]
                return self.send_file(job["dir"] / parts[2], kind, download="download" in url.query)
        self.reply(404, {"error": "Not found."})

    def post(self):
        length = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("Content-Type") != "application/json" or length > 100_000:
            self.close_connection = True
            return self.reply(400, {"error": "Bad request."})
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return self.reply(400, {"error": "Bad request."})
        parts = self.path.strip("/").split("/")
        if self.path == "/api/jobs":
            return self.reply(200, start_job(data))
        if parts[:2] == ["api", "jobs"] and parts[3:] == ["cancel"] and parts[2] in jobs:
            return self.reply(200, cancel(jobs[parts[2]]))
        self.reply(404, {"error": "Not found."})

    def send_file(self, path, kind, download=False):
        if not path.is_file():
            return self.reply(404, {"error": "That file has been moved or deleted."})
        size = path.stat().st_size
        first, last, code = 0, size - 1, 200
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if asked and any(asked.groups()) and size:
            if asked[1]:
                first = int(asked[1])
                last = min(int(asked[2] or last), last)
            else:
                first = max(0, size - int(asked[2]))
            if first > last:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        if code == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        if download:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(path.name)}")
        self.end_headers()
        with open(path, "rb") as file:
            file.seek(first)
            left = last - first + 1
            while left > 0 and (block := file.read(min(left, 1 << 20))):
                self.wfile.write(block)
                left -= len(block)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows would otherwise let a second copy share the port.
    allow_reuse_address = sys.platform != "win32"


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is missing. Open start.bat, which downloads it.")
    address = f"http://localhost:{PORT}"
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Clip Cutter is already running at {address}")
        if "--open" in sys.argv:
            webbrowser.open(address)
        sys.exit()
    print(f"Clip Cutter is running at {address}\nClips are saved in {CLIPS}\nClose this window to stop it.")
    if "--open" in sys.argv:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
