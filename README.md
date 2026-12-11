# StarNudge

A low-cost, screenless plate-solving telescope finder: a Raspberry Pi 4, an
IMX462 camera and (optionally) a BNO055 motion sensor in a printed case, driven
entirely from a phone's web browser over the device's own Wi-Fi.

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
the PiFinder project (see below). That grant does not extend to this fork.
StarNudge is a personal, non-commercial build; anyone distributing or selling
it must arrange their own Cedar Detect license or build without it.

The original PiFinder README follows.

---

# PiFinder™
A plate solving telescope finder based around a Raspberry PI, imx296 camera, and custom UI 'hat'

For an overview of what the PiFinder™ is and how it came to be visit the official project website at [PiFinder.io](https://www.pifinder.io/build-yours) 

The PiFinder™ uses the [Cedar Detect](https://github.com/smroid/cedar-detect) and
[Cedar Solve](https://github.com/smroid/cedar-solve) libraries by
[smroid](https://github.com/smroid). Cedar Solve is licensed under Apache-2.0.

**Cedar Detect** is published under the Functional Source License (`FSL-1.1-MIT`),
which permits broad non-commercial use but excludes commercial uses that compete
with Cedar Detect. Because the PiFinder™ is also offered commercially, it bundles
and distributes the Cedar Detect binaries under a **separate license granted
expressly by the copyright holder** — not under the public FSL terms. The prebuilt
binaries live in [`bin/`](./bin/); see [`bin/README.md`](./bin/README.md) for the
full licensing details and a copy of the Cedar Detect license. Note this is
distinct from the PiFinder project's own GPL-3.0 [`LICENSE`](./LICENSE).

Thank you to [smroid](https://github.com/smroid) for all your support of the PiFinder project!

![Banner](./docs/source/images/PiFinder_v3_banner.png)
The PiFinder™ is my attempt to improve my time at my telescope.  I don't get nearly enough of it and I want to enjoy it as much as possible.  So after years of observing with paper charts and, later, a Nexus DSC here is what I felt I was missing:
* **Reliable telescope positioning:**  The Nexus DSC is great, but my scope just isn't built for solid encoder integration.  The slop in the way I have to couple the encoders means poor pointing accuracy.
* **Easy setup:**  The Nexus DSC needs multi-star alignment to understand how the encoders map to the sky.  The process is not terrible, but I'd like to avoid it.
* **Good push-to functionality**:  This is one place the Nexus DSC shines... if it's well aligned.  The catalog system is okay, and once you select and object the screen is clear and helpful to get the telescope pointed correctly.
* **Observation logging**:  I like to keep track of what I see each night.  I don't often sketch, just record what I saw when, with what eyepiece and some basic info about the experience.  If I could do this right at the eyepiece, that'd save time.

My hope is that other people will find this combination of functionality useful, will build their own PiFinder™ and help the whole project improve by making suggestions and potentially contributing to the software.  It's a pretty easy build with off the shelf parts and beginner friendly soldering.  

## Features
* Zero setup: Just turn it on and point it at the sky!  
* Accurate pointing: Onboard GPS determines location and time while the camera determines where the scope is pointing.  Inertial Measurement Unit tracks scope motion and updates sky position between camera solves
* Self-contained:  Includes catalog search/filtering, sky/object charting, push-to guidance and logging all via the screen and keypad on the unit.
* Dark site friendly:  Red OLED screen and soft backlit keys have wide brightness adjustment, right down to 'off'. No need for bright cell phones or tablets
* Easy access: Can be mounted by the eyepiece just like a finder.
- Wifi Access Point / SkySafari Integration:  The PiFinder™ can act as a WIFI access point to connect your tablet or phone to sync SkySafari or other planetarium software with your scope.

## Build Your Own
The PiFinder™ is fully open-source hardware and software.  You can order PCB's and 3d print the case with the files in this repo and order all the parts from the [parts List](https://pifinder.readthedocs.io/en/release/BOM.html).

If you would like pre-assembled units, kits or other items to jump start your PiFinder™ journey, visit [PiFinder.io](https://www.pifinder.io/build-pifinder) to see what's available and place an order.

## Docs

* [Quick Start](https://pifinder.readthedocs.io/en/release/quick_start.html)
* [User Manual](https://pifinder.readthedocs.io/en/release/user_guide.html)
* [Parts List](https://pifinder.readthedocs.io/en/release/BOM.html)
* [Build Guide](https://pifinder.readthedocs.io/en/release/build_guide.html)
* [Software Setup](https://pifinder.readthedocs.io/en/release/software.html)
* [Developer Guide](https://pifinder.readthedocs.io/en/release/dev_guide.html)

## Releases and Updates

If you are using a PiFinder, I recommend you watch releases in this repo.  Click the 'Watch' button up at the top right of the page, choose 'Custom' and then 'Releases' to make sure you don't miss any new features!

![PiFinder™ on my Dob](./images/PiFinder_on_scope.jpg)

If you'd like to learn more about how it works, and potentially build your own, everything you need should be here.  I recommend starting with the [User Manual](https://pifinder.readthedocs.io/en/release/user_guide.html) and then checking out the build process using the links below.

## Discord
Join the  [PiFinder™ Discord server](https://discord.gg/Nk5fHcAtWD) for support with your build, usage questions, and suggestions for improvement.

