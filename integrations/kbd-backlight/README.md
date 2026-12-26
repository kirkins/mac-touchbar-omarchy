# Touch Bar keyboard backlight

`dfr-kbd-backlight` is a narrow desktop-user receiver for the keyboard
backlight LED (`/sys/class/leds/kbd_backlight`). It accepts only `get` and
`set 1..100` over its own abstract AF_UNIX socket
`dfr-kbd-backlight-<uid>`. Requests cannot supply device names, paths or
commands. The daemon verifies the receiver runs as the seat's desktop user;
the receiver permits that user and the daemon's `tiny-dfr` account (`nobody`
on installs without it), matching the audio and display-brightness
boundaries.

It drives `brightnessctl -c leds -d kbd_backlight` with linear percentages
(1..100%), reading state back from `brightnessctl -m info` after every set,
the same confirmation pattern the display-brightness receiver uses.

## Deployment note: the LED needs explicit write access

Unlike the panel backlight, this LED may not be writable through the
existing paths on every machine:

- On the observed MacBookPro17,1 (M1, 2020) the LED ships `0644
  root:root`, logind's `SetBrightness` denies the `leds` subsystem, and
  kernfs does not support POSIX ACLs (`setfacl` fails with "Operation not
  supported").

Deployment therefore needs one tmpfiles line that makes the LED writable.
Grant it to a group the desktop user is in (or accept world access on a
single-user machine):

```
z /sys/class/leds/kbd_backlight/brightness 0666 root tiny-dfr -
```

Apply with `systemd-tmpfiles --create`; tmpfiles re-applies it at every
boot. With this line the helper's `brightnessctl` calls write sysfs
directly and no other policy, udev or sandbox change is required. Without
it the receiver answers `error` to every request and the slider stays at
its last level; report that failure with its exact error rather than
loosening anything else.

## Wiring

After local landing approval, install the checked script as
`~/.local/bin/dfr-kbd-backlight` (0755) and the unit as
`~/.config/systemd/user/dfr-kbd-backlight.service` (0644), then enable it
for the graphical session (it is part of the standard helper set). Install
the checked Touch Bar binary, then add one `KbdBacklightSlider` action
where the keyboard backlight belongs — on the home bar it pairs well with
the shipped `backlight_high` icon, next to `BrightnessSlider`:

```
{ Icon = "backlight_high", Action = "KbdBacklightSlider", Stretch = 2 },
```

The slider draws its own glyph (a keyboard-light bar with rays above), so
it stays distinct from the display sun and the volume speaker. Preserve
backups of the installed binary and configuration, and remove/disable only
this added user receiver plus the tmpfiles line when rolling back.

## Protocol

Rust transport matches the audio and display sliders: same `LevelControl`
protocol, `get` / `set N` over the abstract socket, reply `ok <percent>
0`. Verified end to end on MacBookPro17,1 (M1 13-inch, 2020), Omarchy
(Aurora) with kernel 7.3: set 60% reads back 60 on the 255-level LED.
