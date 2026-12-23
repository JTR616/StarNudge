# StarNudge

A low-cost, screenless plate-solving telescope finder: a Raspberry Pi 4, an
IMX462 camera and (optionally) a BNO055 motion sensor in a printed case, driven
entirely from a phone's web browser over the device's own Wi-Fi.

![StarNudge in its printed case](./starnudge-build/StarNudge.png)

**StarNudge is a fork of [PiFinder](https://github.com/brickbots/PiFinder)** and
is not affiliated with or endorsed by the PiFinder project. All of the plate
solving, catalogs and positioning are PiFinder's work; StarNudge removes the
hardware it does not have and adds a phone-first interface. It is licensed
GPL-3.0, the same as PiFinder (see [`LICENSE`](./LICENSE)).

What StarNudge changes (branch `starnudge`):

* **Phone page** at `http://starnudge.local/go` (also the front page): search,
  "tonight's best", whole-catalog browsing (Messier, Caldwell, Herschel 400,
  TAAS 200, bright stars) filtered to what is up now, push-to arrows, focus,
  alignment, sites, clean shutdown.
  Code: `python/PiFinder/starnudge_web.py`, `python/views/starnudge.html`.
* **Star chart on the phone** (Chart tab): the sky as it looks from where you
  stand, with constellation figures, the showpiece objects and planets, the
  target, and a cross-hair that follows the telescope. Drag and pinch to look
  around; tap an object to make it the target. The align view lays the same
  figures and star names over the live camera picture. The browser does the
  drawing; the device sends the sky once (`astro_data/starnudge_sky.json.gz`,
  built by `python -m PiFinder.starnudge_chart`).
* **Sync on the Go tab.** With a target chosen, a camera lock, and the turn
  and tilt numbers both at 1 degree or less, the Go tab offers "Sync on this
  target": centre the object in the eyepiece, press it, and StarNudge
  re-aligns on it (it asks the solver where that object falls in the camera
  frame and saves that as the alignment point, exactly as the Align screen
  does). It asks before changing anything, refuses while the telescope is
  moving or when the object is not in the camera's view, and "Undo sync" puts
  the previous alignment back.
* **Lives on the phone's home screen.** The page carries an icon and the
  settings a phone needs to keep it like an app. On an iPhone: open it in
  Safari, tap Share, then Add to Home Screen; it then opens full screen with
  no address bar. On Android: browser menu, Add to Home screen; because the
  page is served over plain http on your own Wi-Fi, Android may open it as a
  normal browser tab instead of full screen. Add it from
  `http://starnudge.local` so the icon works on any network the device joins.
* **No GPS, keypad or screen needed.** The phone supplies the time; the location
  is a saved site. PiFinder's own menus stay available on the Remote page.
* **Fits a 1 GB Raspberry Pi 4.** The 131,000-entry WDS double-star catalog is
  not loaded, rarely used screens load on demand, and compressed RAM swap
  (zram) is enabled.
* **Wi-Fi network `StarNudgeAP`** (WPA2, password `starnudge`; change it in
  `/etc/hostapd/hostapd.conf`), **network name `starnudge`.**

* **Honest status.** The phone page says "Locked on" only while fresh solves
  keep arriving. About 2 seconds after the last good one it says "Checking"
  (numbers still shown, no ON TARGET); after 5 seconds the position is dimmed
  and labelled with its age. A camera or solver that has stopped is reported
  with a prompt to restart.
* **Recovers by itself.** systemd restarts the software if it crashes, is
  killed for memory, or its web server dies. If the camera, solver or
  integrator process stops on its own, the software exits so systemd starts it
  again (`"restart_on_crash": true`; at most twice in ten minutes, after which
  it stays up and the phone page reports the fault). It only exits when
  systemd is confirmed to be set to restart it (the drop-in from migration
  `starnudge_3`); otherwise it stays up and the page reports the fault. A
  damaged `config.json` is moved aside and the device starts on defaults.
* **Two restarts on the Setup tab.** "Restart" restarts the software only
  (about a minute); "Restart the whole device" reboots the Pi.
* **The phone's clock is the clock.** The page sends the time when it opens,
  and again whenever the device's clock disagrees with the phone by more than
  30 seconds.
* **Requests that change something must be JSON.** Any `POST` under `/sn/`
  without a JSON content type is refused (415), so a plain web form on another
  page cannot drive the device. The `/sn/` routes have no password: anyone on
  the device's own Wi-Fi, or in Client mode anyone on the network it joined,
  can use them, including the Wi-Fi mode switch.
* **Wi-Fi mode on the Setup tab, and a way back.** Setup switches between
  Access Point (the device's own network) and Client (it joins a network it
  knows, such as an observatory's); either restarts the device. Networks and
  their passwords are still added on PiFinder's Network page. If the device
  starts in Client mode and has no network address 90 seconds after power-on,
  it switches itself to Access Point and reboots, so it can always be reached
  (`"wifi_fallback": true`, `python/PiFinder/starnudge_wifi.py`). After such
  a fallback, shutting down from the phone page saves Client mode again, so
  the next power-on looks for a known network; if the plug is pulled instead
  it stays an access point. It is tried at most twice in a row and decided
  once per boot, so it cannot loop and a network that drops out later does
  not trigger it.
* **Update from the phone, with a way back.** The Setup tab shows the
  installed version, looks for a newer one on this repository's `starnudge`
  branch, and installs it (the device must be on a Wi-Fi network with
  internet, so in Client mode). It only moves forwards along that branch, and
  refuses if software files on the device were changed by hand. Changed
  Python and JSON files are checked to be well-formed before the software
  restarts. After the restart the update counts as done only once the phone
  page answers on the device; if it has not within 4 minutes, or within two
  starts, the previous version is put back and that update is not offered
  again (`python/PiFinder/starnudge_update.py`, log in
  `~/PiFinder_data/starnudge_update.log`). System steps an update runs
  (packages, migrations) are not undone. **Everything pushed to `starnudge`
  is an update every device will be offered**, so changes are tried on
  another branch first.
* **Software updates come from this fork only.** PiFinder's own update screen
  reads StarNudge's manifest, not upstream's, so it cannot move the device
  onto a stock PiFinder build.
* **Motion sensor, switched on from the phone page** (Setup tab; off by
  default, `"imu_type": "none"`). Two things are handled that a PiFinder does
  not need (`python/PiFinder/starnudge_imu.py`):
  * *Mounting is learned, not assumed.* This case has no entry in PiFinder's
    IMU-to-camera table, and a home build may have the sensor or camera fitted
    another way round. With `"imu_mount": "auto"` the mounting is worked out
    from the telescope's own moves between plate solves, and dead-reckoning
    stays off until it is known, so a wrong guess can never move the pointing
    the wrong way. It is remembered in `~/PiFinder_data/starnudge_imu_mount.json`.
  * *Bad reads are repaired.* The BNO055 on a Pi's I2C bus returns the first
    bit of a byte wrong in roughly one reading in four (measured at the stock
    10 kHz). With `"imu_read_check": true` those are put right or re-read
    before use.

All of it is switched by options in `default_config.json` (`gps_type`,
`keyboard_type`, `imu_type`, `imu_mount`, `imu_read_check`, `excluded_catalogs`,
`preload_ui`, `starnudge_home`, `restart_on_crash`, `wifi_fallback`).

**Install** on a Pi already running a PiFinder SD card image, with the Pi on a
Wi-Fi network that has internet:

```
curl -sL https://raw.githubusercontent.com/JTR616/StarNudge/starnudge/starnudge_install.sh | bash
sudo reboot
```

**Build your own:** the parts list, the 3D-printed case and step-by-step build
instructions are in [`starnudge-build/`](./starnudge-build).

**Cedar Detect licensing:** the bundled Cedar Detect binaries are licensed to
the PiFinder project (see Credits below). That grant does not extend to this
fork. StarNudge is a personal, non-commercial build; anyone distributing or
selling it must arrange their own Cedar Detect license or build without it.

---

## Credits

StarNudge is built on [PiFinder](https://github.com/brickbots/PiFinder)
release 2.6.4. The plate solving, catalogs, positioning and the menus on the
Remote page are the PiFinder project's work, published under GPL-3.0 (see
[`LICENSE`](./LICENSE)). PiFinder is that project's name and trademark;
StarNudge is a separate, modified version and is not affiliated with or
endorsed by it. To learn about PiFinder or buy one, visit
[PiFinder.io](https://www.pifinder.io/). PiFinder's
[user manual](https://pifinder.readthedocs.io/en/release/user_guide.html)
describes the menus that StarNudge keeps on the Remote and Network pages.

PiFinder, and so StarNudge, uses the
[Cedar Detect](https://github.com/smroid/cedar-detect) and
[Cedar Solve](https://github.com/smroid/cedar-solve) libraries by
[smroid](https://github.com/smroid). Cedar Solve is licensed under Apache-2.0.

**Cedar Detect** is published under the Functional Source License
(`FSL-1.1-MIT`), which permits broad non-commercial use but excludes commercial
uses that compete with Cedar Detect. Because PiFinder is also offered
commercially, it bundles and distributes the Cedar Detect binaries under a
separate license granted expressly by the copyright holder, not under the
public FSL terms. The prebuilt binaries live in [`bin/`](./bin/); see
[`bin/README.md`](./bin/README.md) for the full licensing details and a copy of
the Cedar Detect license. This is distinct from the GPL-3.0
[`LICENSE`](./LICENSE) that covers the rest of the software.
