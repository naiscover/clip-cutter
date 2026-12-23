# Clip Cutter

Paste a YouTube link, pick the part you want, and save it as a video, GIF or MP3.
Only the chosen part is downloaded.

**[Website and download](https://naiscover.github.io/clip-cutter/)**

## Run it

You need 64-bit Windows 10 or 11.

1. Unzip the whole folder.
2. Open `start.bat`. The first launch downloads about 210 MB of tools into the `tools` folder.
3. The app opens at http://localhost:5178. Close the black window to stop it.

Everything you cut is also kept in the `clips` folder. To remove the app, delete its folder.

## For developers

- `server.py` does the cutting, `index.html` is the page, and `launch.ps1` fetches the tools.
- `test_clips.py` cuts real clips through the running app and checks them, so it needs internet and `ffprobe`.
- `build_zip.py` makes the download. `docs` is the website.

## Good to know

This is made to run on your own computer. YouTube tends to block downloads from hosting
companies, and its terms restrict downloading, so use it for your own videos or ones you
have permission to clip.

## Made with

[yt-dlp](https://github.com/yt-dlp/yt-dlp), [ffmpeg](https://ffmpeg.org/), [Deno](https://deno.com/)
and [uv](https://github.com/astral-sh/uv). They are downloaded from their own release pages, not included here.
The sample clips on the website are from [Big Buck Bunny](https://peach.blender.org/),
© Blender Foundation, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).
