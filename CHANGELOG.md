# Changelog

## 0.5.2
- List mode can flow right instead of down: rows fill top to bottom, then start a new column, and the list scrolls sideways. The choice is remembered

## 0.5.1
- The tile size slider is remembered across Orca restarts, like the List/Grid choice and the retry settings (#29)

## 0.5.0
- List mode: a List/Grid button swaps the camera grid for one row per printer with model, host, state, progress, time left, job name, nozzle/bed/chamber temperatures, and Pause/Cancel. Cameras are off in the list; click a row for the fullscreen view. The choice is remembered (#4)
- A printer that misses a status poll is retried every 10s for a minute before backing off to every 5 minutes
- Fixed: a `bambu://` camera stopped the page script during load, which broke status, snapshots and controls for every tile (0.4.3)
- Fixed: after a printer refused a command, the confirm button stayed disabled

## 0.4.3
- Bambu A1 and P1 cameras without a relay: an Extra cameras line `Name = bambu://ACCESS_CODE@PRINTER_IP` reads JPEG frames from the printer's port 6000 feed. Snapshot path only: every 10s in the grid, every 2s zoomed. Access codes are masked in the log. Untested on real hardware (#24)

## 0.4.2
- Only one status request per printer is in flight at a time. A zoomed tile polls every 3s, and a slow printer (the Snapmaker U1 can take 4-8s) piled up requests that starved its camera into a stutter (#22)

## 0.4.1
- Docs: Snapmaker U1 setup guide (#23) and Bambu Lab guide

## 0.4.0
- Extra cameras: the config page takes `Name = stream URL` lines for cameras that are not tied to a printer preset, such as a Bambu printer behind a go2rtc relay. These tiles are camera-only: no status polling and no print controls (#19, #20)
- A print host that already carries a query string is used as the stream URL as-is instead of having a webcam path appended (#17)

## 0.3.2
- Live tiles reopen a camera stream that goes silent for 10s with the socket still open (logged as `stream_stalled`); the Snapmaker U1 starves long-lived clients this way and the tile froze on its last frame

## 0.3.1
- Snapshots try every candidate URL again; a printer that was offline had its tile stuck on the last fallback URL and showed "no stream" after it came back

## 0.3.0
Rendering rewrite. 0.2.5 to 0.2.7 were unreleased steps toward this.
- Idle printers no longer hold a video stream: Python takes one JPEG snapshot every 10s and the page draws it on a canvas. Every tile is status-polled every 10s to tell idle from printing (#7)
- Tiles scrolled out of view, filtered out, or on a hidden Orca tab stop streaming
- Live tiles try fetch-and-canvas first and fall back to the multipart <img> that Orca's web view currently requires; WebKit's <img> loader leaks a Mach port per frame until macOS kills the tab (#9), so limiting it to printers mid-print is what keeps the tab alive overnight
- Elegoo: video is cycled before a live reload only; unhandled JS rejections and the fetch refusal reason are logged

## 0.2.4
- Elegoo: cycle the camera before each tile reload and wait 2s, so the 15-minute refresh no longer kills the tile for up to a minute

## 0.2.3
- Elegoo: cycle video Enable=0 then 1 over SDCP; the camera leaks client slots and answers "500 too many client" until it is disabled once

## 0.2.2
- Elegoo: enable the camera over SDCP at page load and whenever its tile dies; the Centauri Carbon boots with video off (#12)
- Request one network grant per printer host at load instead of re-prompting per URL after a printer reboot (#11)
- Close the old stream before reloading a tile so single-viewer cameras do not see two clients (#10)

## 0.2.1
- Re-request live tiles every 15 minutes and reload a tile on click; a stalled MJPEG stream never fires an error (#6)
- A stream URL that has delivered a frame no longer falls back to the next candidate on a later error

## 0.2.0
- Adds support for Snapmaker U1 printers at `/webcam/stream.mjpg`

## 0.1.0
- Initial release
