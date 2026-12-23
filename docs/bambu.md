# Bambu Lab printers

Flotilla can show a Bambu camera in a tile, with some setup. You get the camera only: no print status and no pause, cancel or stop buttons.

| Series | Status |
|---|---|
| X-series (X2D reported working; X1 and X1C use the same kind of feed) | Works through a go2rtc relay, described below |
| A1, A1 mini, P1P, P1S | Built in from 0.4.3, no relay, see [A1 and P1](#a1-and-p1) below. Untested on real hardware yet |

Needs Flotilla 0.4.0 or later.

## Why it needs a relay

Flotilla tiles show an MJPEG stream over plain HTTP, which is what Moonraker, OctoPrint and Elegoo printers serve. An X-series Bambu serves RTSPS instead: encrypted video on port 322, with a self-signed certificate and the printer's access code as the password. Orca's plugin page cannot play that, so a small program on your computer has to translate it. [go2rtc](https://github.com/AlexxIT/go2rtc) does that, with ffmpeg doing the conversion to MJPEG.

Bambu presets also have no print host in Orca, so Flotilla does not make a tile for them on its own. You add the camera by hand in step 4.

## Setup (X-series)

### 1. Printer

- Turn on the LAN liveview setting on the printer ("LAN Only Liveview" in the network settings).
- Note the printer's IP address and its access code, both shown on the printer's network screen.

### 2. go2rtc and ffmpeg

Download [go2rtc](https://github.com/AlexxIT/go2rtc/releases) and [ffmpeg](https://ffmpeg.org/download.html) and put both executables in one folder. In the same folder, create `go2rtc.yaml`:

```yaml
streams:
  x2d:
    - rtspx://bblp:ACCESS_CODE@PRINTER_IP:322/streaming/live/1
    - ffmpeg:x2d#video=mjpeg
api:
  listen: "127.0.0.1:1984"
ffmpeg:
  bin: ffmpeg
```

Replace `ACCESS_CODE` and `PRINTER_IP`. `x2d` is just a name; if you change it, change it in all three places (the stream name, the `ffmpeg:` line and the URL in step 4).

- The second source line is required. Without it go2rtc has no MJPEG output for Flotilla to read.
- `listen: "127.0.0.1:1984"` keeps the relay reachable from your own computer only.
- The file holds your access code in plain text.

### 3. Start go2rtc

go2rtc splits the ffmpeg path on spaces, so a full path such as `C:\Program Files\...` breaks. Keep `bin: ffmpeg` in the config and start go2rtc from a script that puts its folder on `PATH` first.

Windows, `start.bat` in the same folder:

```bat
@echo off
cd /d "%~dp0"
set "PATH=%~dp0;%PATH%"
go2rtc.exe
```

macOS or Linux, `start.sh` in the same folder:

```sh
#!/bin/sh
cd "$(dirname "$0")"
PATH="$PWD:$PATH" ./go2rtc
```

Check it before touching Flotilla: open `http://127.0.0.1:1984/api/stream.mjpeg?src=x2d` in a browser. You should see the camera. go2rtc has to be running whenever you want the tile to work.

### 4. Flotilla

Open Flotilla's config page in Orca and add a line under **Extra cameras**, then save:

```
X2D = http://127.0.0.1:1984/api/stream.mjpeg?src=x2d
```

The part before `=` is the tile's name. Reopen the Flotilla tab: the tile streams live and reads "camera only".

## If it does not work

- **Nothing at the URL in a browser:** the problem is on the go2rtc side. Its window prints the reason; the usual ones are a wrong access code or IP, LAN liveview being off, or ffmpeg not being found.
- **Works in a browser but the tile says "no stream":** check the line in Extra cameras for typos, then click **Log** in the Flotilla tab and look for `stream_dead`.
- **The line is gone after restarting Orca:** that is [#18](https://github.com/bmelton/flotilla/issues/18). Please add your Orca version and OS to the issue.

## A1 and P1

These printers send plain JPEG frames rather than video, so Flotilla reads the camera itself (#24). You don't need go2rtc.

1. On the printer, note its IP address and access code from the network screen. If the camera does not show up, turn on LAN liveview there too.
2. Add a line under **Extra cameras** on Flotilla's config page, then save:

   ```
   A1 = bambu://ACCESS_CODE@PRINTER_IP
   ```

The tile updates every 10 seconds in the grid and every 2 seconds when zoomed. The camera itself sends only about one frame a second. The access code is stored in plain text in Flotilla's config; Flotilla's log shows it as `***`.

This has only been tested against a simulated printer. If you have an A1 or P1, please report whether it works in [#24](https://github.com/bmelton/flotilla/issues/24), with your log attached. A `snap_failed` entry saying the printer closed the camera socket usually means a wrong access code.

## If you set this up before 0.4.0

Earlier versions needed a cloned preset with the relay URL as its print host, ending in `&x=`. Add the Extra cameras line above and delete that preset, otherwise you get two tiles.

## Credit

This setup was worked out and reported by Prokzi, on an X2D with Windows 10.
