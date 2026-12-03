# ztp: simple ZTP HTTP server for Cisco Catalyst (IOS XE)

A single-file, dependency-free Python tool (`ztp.pyz`) that serves the HTTP side of Zero Touch Provisioning. A factory-default Catalyst gets an address and a script URL from DHCP (dnsmasq or Technitium, which you run yourself), downloads the script from this tool, and the script upgrades the image (if needed) and applies a config. Every step is logged to stdout.

> **Status: not tested on hardware.** The IOS XE commands were written from general knowledge and could not be checked against Cisco documentation or a device. See [Notes and deviations](#notes-and-deviations) and the [hardware checklist](#hardware-validation-checklist).

## Quick start

Download `ztp.pyz` from the GitHub Releases page (or run `scripts/build.sh`), copy it to the laptop. Needs Python 3.10+ and nothing else; it works offline.

```
./ztp.pyz --image cat9k_iosxe.17.09.04a.SPA.bin --config day0.cfg
```

| Option | Meaning |
|---|---|
| `--image PATH` | software image to serve (default: `$ZTP_IMAGE`). Without `--config` devices are only upgraded, no config is applied |
| `--md5 HEX` | expected MD5 of `--image`, copied from Cisco's download page. Startup fails if the file doesn't match. Without it the tool hashes the file itself, which cannot detect an image that was already corrupt when downloaded (the device would verify the corrupt copy against its own hash and install it) |
| `--config PATH` | plain IOS CLI config to serve (default: `$ZTP_CONFIG`). Without `--image` devices are only configured, never upgraded. At least one of `--image`/`--config` is required unless `--devices` is used |
| `--devices CSV` | per-device files, one line per device: `serial,image[,md5[,config]]` (leave md5 empty to skip it: `FOC1,a.bin,,day0.cfg`). `#` comments and blank lines are ignored, relative paths are relative to the CSV, serials are case-insensitive. A line without a config skips the config step for that device. With this option `--image`/`--config` become optional defaults for serials not in the CSV |
| `--exclusive` | with `--devices`: serials not in the CSV are refused (404 on `/plan`, the script reports `failed`) instead of getting the defaults |
| `--bind ADDR` | default `0.0.0.0` |
| `--port N` | default `8080` |
| `--version-override STR` | target version; default is parsed from the image filename (`17.09.04a` from `cat9k_iosxe.17.09.04a.SPA.bin`). Startup fails if it cannot be parsed and no override is given, so a reload loop is impossible |
| `--advertise HOST[:PORT]` | server address written into the device script; default is the `Host` header of the `/ztp.py` request |
| `--version` | print version |

File names may only contain letters, digits and `. _ + -`. It runs until Ctrl-C (exit 0). Startup errors exit non-zero.

### Flow

1. Device boots with no startup-config, enters ZTP, DHCP gives it an address and option 67 = `http://<laptop-ip>:8080/ztp.py`.
2. `GET /ztp.py`: the rendered script is served.
3. Script reports `started`. If the running version differs from the target: removes inactive packages (`install remove inactive`), skips the download if the image is already on flash with the right MD5, otherwise checks free flash, `GET /image/<name>`, `verify /md5`. An EEM applet then runs `write memory`, `install add`, `write erase`, `install activate`. The device reloads.
4. After the reload ZTP runs again. The version now matches, so the script runs `install commit`, removes the old packages, and does `GET /config/<name>`, verifies MD5, `configure replace flash:<name> force`, `write memory`, reports `complete`.

Endpoints (exact paths only, nothing else is served): `GET /ztp.py`, `GET /plan/<serial>` (JSON: which image/config this serial gets; the script fetches it right after reporting `started`), `GET /image/<image-name>`, `GET /config/<config-name>`, `POST` or `PUT /event`, `POST` or `PUT /log/<serial>` (the script's own log, printed as `DEVLOG` lines).

## Running as a systemd service

```
sudo install -d /opt/ztp
sudo install -m 755 ztp.pyz /opt/ztp/
sudo install -m 644 cat9k_iosxe.17.09.04a.SPA.bin day0.cfg /opt/ztp/
sudo cp examples/ztp.service /etc/systemd/system/   # edit the --image/--config names first
sudo systemctl daemon-reload
sudo systemctl enable --now ztp
journalctl -u ztp -f
```

To serve a different image or config, edit the unit (`sudo systemctl edit --full ztp`) and `sudo systemctl restart ztp`. Files must stay world-readable because the unit runs as a dynamic user.

## DHCP setup

### dnsmasq

The following is an example that gives Cisco devices their own range, selected by option 60 (Vendor Class Identifier):

```
interface=<lan-interface>
bind-interfaces
log-dhcp
dhcp-vendorclass=set:cisco,<VENDOR-CLASS-STRING>
dhcp-range=tag:cisco,192.168.50.100,192.168.50.150,255.255.255.0,1h
dhcp-option=tag:cisco,option:router,192.168.50.1
dhcp-option=tag:cisco,67,"http://192.168.50.1:8080/ztp.py"
dhcp-ignore=tag:!cisco
```

* **Find the real Vendor Class string.** It is not confirmed what a Catalyst in ZTP state sends in option 60 (`ciscopnp` appears in Cisco PnP, but don't assume). Run dnsmasq with `log-dhcp` (or `--log-dhcp`), power on a factory-reset device, and read the vendor class from the log. `dhcp-vendorclass` matches by substring. `<VENDOR-CLASS-STRING>` is a placeholder until you have confirmed it.
* `dhcp-boot` is **not** a substitute: it sets the header boot-file field, not option 67.
* TFTP is not needed for this HTTP flow (optional).
* `dhcp-ignore=tag:!cisco` makes dnsmasq ignore non-Cisco clients on this LAN. Remove it if the same LAN also needs ordinary DHCP.
* Firewall: allow the HTTP port from the LAN, e.g. `sudo ufw allow in on <lan-interface> to any port 8080 proto tcp`, the same port over UDP for device syslog (`... port 8080 proto udp`), plus UDP 67 for DHCP.

## Technitium DNS Server

Tested with a Catalyst: in the DHCP scope, set **Boot File Name** to the full script URL, e.g. `http://192.168.50.1:8080/ztp.py`. The device picks it up and fetches the script.

Unlike dnsmasq, Technitium scopes **cannot be filtered on the Vendor Class Identifier** (option 60). Every client in the scope gets the boot file setting, so use a scope (or VLAN) that only the switches being provisioned are on.

## Resetting a device to factory state

ZTP only starts with no startup-config. On the switch:

```
write erase
delete /force vlan.dat
reload
```
(Answer prompts as needed. Make sure the device boots in install mode and that no leftover `boot system` config remains.)

## Security

There is no authentication and no TLS: plain HTTP, meant only for an isolated provisioning LAN. The config file and image are served to anyone who can reach the port, so do not put secrets in the config that you cannot afford to expose.

## Logging and troubleshooting

Log lines are prefixed with the device's serial number. Only the first lines, before the script has reported in, show the IP, because the server doesn't know the serial yet. The `DEVICE registered` line links the two once. The registry is in memory only.

```
2026-12-02 17:10:03 INFO  192.168.50.101  first contact
2026-12-02 17:10:03 INFO  192.168.50.101  GET /ztp.py  200  6.0 KB  0.01s
2026-12-02 17:10:03 INFO  192.168.50.101  STATE script fetched (server address 192.168.50.1:8080)
2026-12-02 17:10:05 INFO  192.168.50.101  DEVICE registered serial=FCW1234ABCD model=C9300-24P version=17.6.1
2026-12-02 17:10:05 INFO  FCW1234ABCD  EVENT stage=started msg="model=C9300-24P version=17.6.1"
2026-12-02 17:10:05 INFO  FCW1234ABCD  PLAN image=cat9k_iosxe.17.09.04a.SPA.bin config=day0.cfg
2026-12-02 17:10:06 INFO  FCW1234ABCD  GET /image/cat9k_iosxe.17.09.04a.SPA.bin  200  started, 1.2 GB
2026-12-02 17:12:41 INFO  FCW1234ABCD  GET /image/cat9k_iosxe.17.09.04a.SPA.bin  200  complete, 1.2 GB in 156s (62 MB/s)
2026-12-02 17:12:41 INFO  FCW1234ABCD  STATE image fetched
2026-12-02 17:20:10 INFO  FCW1234ABCD  EVENT stage=config_applied msg="day0.cfg"
```

| Symptom | Meaning |
|---|---|
| No `/ztp.py` request | DHCP option 67 is not reaching the device: check the vendor class match, `log-dhcp`, the firewall, that the device is in factory state |
| `/ztp.py` but no image fetch | version already matches (device skipped the image), or the script failed early (check the device console) |
| `aborted by client` on the image | the device dropped the transfer (reload, flash full, network) |
| Image complete, then ZTP fetches `/ztp.py` again but no `/config/...` | post-install reload happened; if the image keeps being fetched the target version doesn't match what the image installs: use `--version-override` |
| No `EVENT` lines | expected possibly: callbacks are best-effort (see below). The file fetches are the primary signal |

### Device syslog

The script points the switch's syslog at ztp-cli (`logging host <server> transport udp port <http-port>`, `logging trap informational`). The server listens on UDP on the same port number as HTTP, so no root is needed, and prints each message as `<serial>  SYSLOG ...`. This is the live view of what IOS itself is doing, including while the install applet runs. Each applet step logs a `ZTP: <step>: <command output>` line, so you can see how far the upgrade got:

```
journalctl -u ztp | grep 'SYSLOG.*ZTP:'
```

If the UDP port can't be bound, the server warns and carries on without syslog. The final `configure replace` removes the logging config, like everything else ZTP added.

### Event callbacks

The script sends JSON progress events (`started`, `image_skip`, `image_downloading`, `image_verified`, `image_installing`, `config_downloading`, `config_applying`, `config_applied`, `config_skip`, `complete`, `failed`) to `/event`. A failure to report never fails provisioning. Guest Shell has no network path to the server, so the script never opens a connection itself. It writes JSON to `/bootflash/guest-share/` and runs IOS `copy flash:guest-share/event.json http://<server>/event` (an upload, hence `PUT` is accepted). The plan is fetched the same way in reverse: `copy http://<server>/plan/<serial> flash:guest-share/plan.json`. The serial is in the path because `?` triggers CLI help in IOS. The script also uploads its own log (every command and its output) to `/log/<serial>` before the install, before the config replace (which can remove Vlan1's address), and at the end; the server prints each line as `<serial>  DEVLOG ...`. **Unverified on hardware:** the upload method IOS uses and whether it sends `Content-Length` (the server requires it).

## Notes and deviations

Nothing here could be checked against Cisco documentation or hardware. Verify before relying on it. All command strings are constants at the top of `src/ztp/templates/device_script.py.tmpl`.

* Install and cleanup run as EEM applets (`ztp-upgrade`, `ztp-cleanup`), taken from an earlier ZTP script that was tested on hardware, because `write erase` and `install remove inactive` prompt and `cli()` can't answer prompts. IOS XE won't install with an unsaved config, and a saved config stops ZTP from running after the reload, hence `write memory` → `install add` → `write erase` → `install activate`. New and unverified: `sync yes` on the cleanup applet, so the script waits for it before checking free flash.
* The install is not committed in the run that starts it. The run after the reload runs `install commit` (unchecked; it errors harmlessly when nothing is pending), so an image that never boots far enough to run ZTP rolls back. If the device hasn't reloaded 1800 s after starting the install, the script runs `show event manager history events`, `show install summary` and `show logging | include ZTP|EEM|HA_EM|INSTALL`, uploads that with its log, and reports `failed`. (The applet's `maxrun` was 900 s in the older script; it is 1800 s here because `install add` of a large image alone can take minutes.)
* `file prompt quiet` is configured at the start of the script to suppress copy confirmations. The config replace removes it; with no config assigned the script removes it itself.
* `verify /md5 flash:<file> <md5>` is expected to print `Verified`; any output containing `error`, `fail`, `timed out` etc. is treated as failure.
* Config is applied with `configure replace flash:<cfg> force`, deliberately not a merge, so nothing from ZTP stays (the Vlan1 DHCP it sets up, the EEM applets). It is MD5-verified after download. The replace output is not checked, as in the tested older script, because it echoes config lines that can look like errors.
* Free-space check compares free flash against the image size only; `install` may need more. If the `dir flash:` output can't be parsed the script warns and continues.
* The running version is read from `Cisco IOS XE Software, Version X` in `show version`. Versions are compared after stripping leading zeros (`17.09.04a` == `17.9.4a`).
* The script runs `main()` at import time unless `_ZTP_NO_AUTORUN` is defined (tests do this). How Guest Shell invokes the script is unverified.
* Reload-loop guard: the install runs at most once per run and only when the running version differs from the target. If you pass a wrong `--version-override`, the device will reinstall after each reload: double-check it.
* The device script uses only Python 3 stdlib and `from cli import cli, configure`.

## Hardware validation checklist

None of this has been tested yet.

- [ ] Device in factory state requests DHCP and receives an address from the Cisco range and option 67.
- [ ] Device fetches `/ztp.py`; the log shows the request.
- [ ] Events, `DEVLOG` and `SYSLOG` lines arrive (the guest-share `copy` transport works; check the upload method and `Content-Length`).
- [ ] Image downloads, MD5 verifies, install and reload happen.
- [ ] After the reload ZTP runs again (startup config was erased), sees the target version, commits the install, skips the image step.
- [ ] Config is fetched and applied, and survives a reload (`write memory` worked).
- [ ] Non-Cisco DHCP clients on the same LAN do **not** get a lease from the Cisco range.

## Development

```
pip install -e '.[dev]'   # pytest, ruff (dev only; runtime has no dependencies)
pytest
scripts/build.sh          # -> dist/ztp.pyz
python3 -I dist/ztp.pyz --version
```
Pushing a tag `v*` builds and attaches `ztp.pyz` to a GitHub Release (`.github/workflows/release.yml`).
