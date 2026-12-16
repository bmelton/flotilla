# Snapmaker U1

To get the U1's camera working well in Flotilla, set up three things on the printer. Each step links to its own project's instructions, which are the up-to-date source.

1. **Enable root access.** On the printer: Settings → Maintenance → Root Access → Agree, then open up SSH. See the [SSH access guide](https://snapmakeru1-extended-firmware.pages.dev/ssh_access).
2. **Install [Bespok3d](https://bespok3d.app/).** Follow its [install instructions](https://bespok3d.app/docs/install/).
3. **Enable Camera HW Accel.** It is on by default in PAXX. Otherwise, install the Camera HW Accel app from Bespok3d.

Then add the U1 as a printer in Orca with its address as the print host, and Flotilla makes a tile for it. Nothing else to configure: Flotilla finds Moonraker for status and controls, and finds the camera at `http://<printer>/webcam/stream.mjpg` on its own. If the tile stays dead, enter that URL by hand on Flotilla's config page.
