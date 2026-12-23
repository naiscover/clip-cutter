"""Cuts real clips through the running server and checks them with ffprobe. Needs internet."""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = f"http://localhost:{os.environ.get('CLIP_CUTTER_PORT', 5178)}"
VIDEO = "aqz-KE-bpKQ"  # Big Buck Bunny, Creative Commons, 10:34 long


def call(path, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data, {"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def ask(**changes):
    return {"id": VIDEO, "cuts": [{"start": 300, "end": 303}], "format": "mp4", "quality": 360, **changes}


def probe(url):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", BASE + url],
                         capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    return {s["codec_type"]: s for s in data["streams"]}, float(data["format"]["duration"])


def cut(name, check, files=1, **changes):
    began = time.time()
    code, job = call("/api/jobs", ask(**changes))
    assert code == 200, (name, job)
    while job["state"] in ("waiting", "working"):
        time.sleep(0.3)
        job = call("/api/jobs/" + job["id"])[1]
    assert job["state"] == "done", (name, job)
    assert len(job["files"]) == files, (name, job)
    for file in job["files"]:
        streams, seconds = probe(file["url"])
        video = streams.get("video", {})
        summary = (video.get("width"), video.get("height"), "audio" in streams, round(seconds, 2))
        assert check(streams, seconds, file), (name, summary, file)
        print(f"ok  {name}: {summary} {file['bytes'] / 1e6:.2f} MB, {time.time() - began:.0f}s  {file['name']}", flush=True)


def near(a, b):
    return abs(a - b) < 0.12


CUTS = [
    ("plain 360p", lambda s, t, f: near(t, 3) and s["video"]["height"] == 360 and "audio" in s, {}),
    ("1080p", lambda s, t, f: near(t, 3) and s["video"]["height"] == 1080, dict(quality=1080)),
    ("4K", lambda s, t, f: near(t, 1) and s["video"]["height"] == 2160,
     dict(quality=2160, cuts=[{"start": 300, "end": 301}])),
    ("mute", lambda s, t, f: near(t, 3) and "audio" not in s, dict(mute=True)),
    ("vertical, 2x, caption", lambda s, t, f: near(t, 1.5) and s["video"]["width"] == 202,
     dict(shape="vertical", speed=2, caption="it's 100% 'fine': [ok], \\ yes")),
    ("joined", lambda s, t, f: near(t, 5),
     dict(join=True, cuts=[{"start": 60, "end": 62}, {"start": 300.5, "end": 303.5}])),
    ("separate", lambda s, t, f: near(t, 2),
     dict(files=2, cuts=[{"start": 60, "end": 62}, {"start": 400, "end": 402}])),
    ("gif", lambda s, t, f: near(t, 3) and s["video"]["width"] == 480 and s["video"]["codec_name"] == "gif",
     dict(format="gif", caption="hello there")),
    ("square joined gif", lambda s, t, f: near(t, 3) and s["video"]["width"] == s["video"]["height"] == 320,
     dict(format="gif", gifWidth=320, shape="square", join=True,
          cuts=[{"start": 60, "end": 61}, {"start": 300, "end": 302}])),
    ("mp3", lambda s, t, f: near(t, 3) and "video" not in s, dict(format="mp3")),
    ("under 1 MB", lambda s, t, f: near(t, 10) and f["bytes"] <= 1_000_000,
     dict(quality=720, limitMb=1, cuts=[{"start": 300, "end": 310}])),
]

BAD = [
    ("wrong site", ask(id="https://example.com/watch?v=aqz-KE-bpKQ")),
    ("backwards cut", ask(cuts=[{"start": 9, "end": 5}])),
    ("past the end", ask(cuts=[{"start": 9000, "end": 9005}])),
    ("not a number", ask(cuts=[{"start": "x", "end": 5}])),
    ("no cuts", ask(cuts=[])),
    ("unknown quality", ask(quality=333)),
    ("long gif", ask(format="gif", cuts=[{"start": 0, "end": 61}])),
    ("negative limit", ask(limitMb=-1)),
]

if __name__ == "__main__":
    links = ["https://youtu.be/aqz-KE-bpKQ?t=30", "youtube.com/shorts/aqz-KE-bpKQ",
             "https://m.youtube.com/watch?list=abc&v=aqz-KE-bpKQ"]
    for link in links:
        code, data = call("/api/video?url=" + urllib.request.quote(link, safe=""))
        assert code == 200 and data["id"] == VIDEO, (link, data)
    for name, body in BAD:
        code, data = call("/api/jobs", body)
        assert code == 400 and data["error"], (name, code, data)
    assert call("/api/jobs", ask(), {"Host": "evil.example"})[0] == 403
    assert call("/api/jobs", ask(), {"Content-Type": "text/plain"})[0] == 400
    print("ok  links and bad requests", flush=True)

    job = call("/api/jobs", ask(quality=1080, cuts=[{"start": 0, "end": 300}]))[1]
    time.sleep(2)
    call(f"/api/jobs/{job['id']}/cancel", {})
    time.sleep(1.5)
    assert call("/api/jobs/" + job["id"])[1]["state"] == "cancelled"
    print("ok  cancel", flush=True)

    failed = 0
    with ThreadPoolExecutor(2) as pool:
        for name, future in [(n, pool.submit(cut, n, c, **o)) for n, c, o in CUTS]:
            try:
                future.result()
            except Exception as error:
                failed += 1
                print("FAILED", name, error, flush=True)
    if failed:
        raise SystemExit(f"{failed} failed")
    print("All passed")
