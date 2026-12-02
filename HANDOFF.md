# HANDOFF: Simple ZTP service for Cisco Catalyst (IOS XE)

You are building a small Python CLI tool that acts as the HTTP side of a Zero Touch Provisioning (ZTP) setup for Cisco Catalyst switches. This document is the full brief: what to build, why, how, and what is out of scope. Read it fully before writing code.

Nothing exists yet. You are starting from an empty repository.

---

## 1. What we are building

A foreground CLI command that starts an HTTP server. A factory-default Cisco Catalyst device on the same LAN gets an IP address and a pointer to a Python script from DHCP (dnsmasq, run separately). The device downloads the script from our server, runs it in its Guest Shell, and the script then:

1. Upgrades the device's software image, if it is not already on the target version.
2. Applies a defined configuration.

All files are served by our HTTP server. Every step is logged to stdout.

Usage:

```
./ztp.pyz --image cat9k_iosxe.17.09.04a.SPA.bin --config day0.cfg
```

The process runs in the foreground until Ctrl-C and logs the ZTP events it sees.

## 2. Environment and constraints (decided, do not relitigate)

| Topic | Decision |
|---|---|
| Language | Python 3, **standard library only** (no runtime dependencies at all) |
| Minimum Python | 3.9 (target machine: Ubuntu laptop, 22.04 has 3.10, 24.04 has 3.12) |
| Target devices | Modern Cisco Catalyst running IOS XE with Guest Shell Python 3. **No Python 2 support.** |
| Distribution | A single executable `ztp.pyz` built with `zipapp`, attached to GitHub Releases |
| Runtime network | The laptop is **offline** (isolated local network with the devices only). Nothing may need pip, internet or a package index at runtime |
| Build machine | Different from the runtime laptop. Building happens on the dev machine / GitHub Actions, never on the laptop |
| DHCP/TFTP | Handled by **dnsmasq, installed and configured by the user**, outside this tool. We do **not** manage, generate or validate dnsmasq config. We only document how to configure it (see section 8) |
| Process model | Runs in the foreground, logs to stdout, exits on Ctrl-C |

## 3. CLI specification

Required:
- `--image PATH`: software image file to serve (e.g. `cat9k_iosxe.17.09.04a.SPA.bin`)
- `--config PATH`: configuration file to serve (plain IOS CLI text)

Optional (keep this list short; do not add more without a reason):
- `--bind ADDR`: default `0.0.0.0`
- `--port N`: default `8080` (avoids needing root; the port goes in the DHCP option 67 URL)
- `--version-override STR`: target version string; by default it is parsed from the image filename (see 6.2)
- `--advertise HOST[:PORT]`: only if needed to override the server address embedded in the device script. Default is to derive it from the `Host` header of the request that fetched the script, so normally no configuration is needed
- `--version`: print the tool version and exit

Startup validation (fail fast with a clear message and non-zero exit):
- Image and config files exist and are readable files.
- Port can be bound.

Startup banner (stdout): tool version, bind address and port, each served file with size, **MD5** and SHA-256, and the URL path the device should be pointed at (`/ztp.py`). If the bind address is `0.0.0.0`, say so plainly and print the URL as `http://<laptop-ip>:<port>/ztp.py`. Do not try anything clever to guess the IP beyond a best-effort listing of local IPv4 addresses.

Compute hashes once at startup. This takes a few seconds for multi-GB images, so print a "hashing..." line first.

Exit codes: 0 on clean Ctrl-C shutdown, non-zero on startup errors.

## 4. HTTP endpoints

Serve **only** these. No directory listing, no arbitrary file serving. Resolve the served files once at startup and map exact URL paths to them, so path traversal is impossible by construction.

| Method | Path | Purpose |
|---|---|---|
| GET | `/ztp.py` | The device-side Python script, rendered from a template with the server URL, image name/size/MD5, config name/MD5 and target version filled in |
| GET | `/image/<image-basename>` | The image file, streamed |
| GET | `/config/<config-basename>` | The config file |
| POST | `/event` | Optional best-effort progress callback from the device script (JSON, see 6.4) |

Notes:
- Use the filename in the path so the file lands on the device's flash under its real name.
- Use `http.server.ThreadingHTTPServer` with a `BaseHTTPRequestHandler` subclass. Stream the image in chunks (e.g. 1 MiB), set `Content-Length`, and handle `BrokenPipeError` / `ConnectionResetError` quietly (log it as an aborted transfer).
- HEAD support is a nice-to-have. Range support is not required.
- Unknown paths return 404. Log them.

## 5. Logging

Everything goes to stdout, one line per event, line-buffered (use `print(..., flush=True)` or `logging` with a stdout `StreamHandler`). Format:

```
2026-12-02 17:10:03 INFO  192.168.50.101  GET /ztp.py  200  4.1 KB  0.01s
2026-12-02 17:10:05 INFO  192.168.50.101  GET /image/cat9k....bin  200  started, 1.2 GB
2026-12-02 17:12:41 INFO  192.168.50.101  GET /image/cat9k....bin  200  complete, 1.2 GB in 156s (62 MB/s)
2026-12-02 17:20:10 INFO  192.168.50.101  EVENT serial=FCW1234ABCD stage=config_applied msg="..."
```

Requirements:
- Replace the default `BaseHTTPRequestHandler.log_message` (it writes to stderr).
- Log image transfers distinctly: start, completion (bytes sent == file size, duration, throughput), or aborted (client disconnected, with bytes sent so far).
- Track simple per-client state (keyed by client IP, and by serial once known from an event) so the log can say things like "first contact", "script fetched", "image complete", "config fetched". Keep it in memory, thread-safe (a lock), no persistence.
- **Primary progress signal is the file fetches themselves**, which always work. The `/event` callbacks are an additional best-effort signal (see 6.4).

## 6. The device-side script (the important part)

The template is served at `/ztp.py`. It runs **on the Catalyst, in Guest Shell**, so:
- It must be **Python 3 and standard library only**, and use Cisco's on-box `cli` module (`from cli import cli, configure, configurep`), which is how ZTP scripts run IOS commands.
- Keep it as a template file in the package (e.g. `src/ztp/templates/device_script.py.tmpl`) and read it with `importlib.resources.files("ztp")...` so it works from inside the zipapp. Use `string.Template` (or a clearly delimited placeholder scheme) for substitution. Escape carefully; the rendered script must be valid Python. A test must `compile()` it.
- Isolate all device interaction (`cli(...)`, reporting) behind a few small functions so the logic can be unit-tested with a fake `cli` module.

### 6.1 Flow

The script must be **idempotent**, because after the image install the device reloads with an empty startup-config and ZTP runs again.

1. Report `started`. Gather serial number and model (`show version` / `show inventory`) and the currently running version.
2. **Image step.** If the running version already equals the target version, skip to step 3. Otherwise:
   1. Check free flash space against the image size; abort with a clear error event if insufficient.
   2. `copy http://<server>/image/<name> flash:<name>`
   3. Verify integrity: `verify /md5 flash:<name> <md5>`. Abort on mismatch (do not install).
   4. Install: `install add file flash:<name> activate commit` (install mode). The device reloads. The script's job for this run ends here.
   5. Attempt the install **at most once per run**, so a failure can never produce a reload loop.
3. **Config step.** `copy http://<server>/config/<name> flash:<name>`, then apply it by copying to `running-config` (merge) and `write memory`. Report `config_applied`.
4. Report `complete`.

On any failure: report `failed` with the reason (best effort), print to the device console/log, and exit non-zero. Never reload on a failed or unverified step.

### 6.2 Target version

Parse from the image filename with a regex (e.g. `cat9k_iosxe.17.09.04a.SPA.bin` gives `17.09.04a`), unless `--version-override` is given. If the filename does not match and no override is given, print a warning at startup and have the script skip the "already on target version" shortcut. In that case it always installs, which is wrong after the reload, so prefer to **fail at startup** and ask for `--version-override`. Your call, but don't leave a reload loop possible.

### 6.3 Server URL inside the script

Derived from the `Host` header of the `/ztp.py` request (or `--advertise` if given). All URLs in the rendered script use it.

### 6.4 Event callbacks (best effort)

The script POSTs small JSON bodies to `/event`, e.g. `{"serial": "...", "stage": "image_downloading", "message": "..."}`. Stages: `started`, `image_skip`, `image_downloading`, `image_verified`, `image_installing`, `config_downloading`, `config_applied`, `complete`, `failed`.

**Unverified risk:** Guest Shell may not have a usable network path to the server during ZTP, in which case `urllib` fails. So:
- Wrap every report in try/except with a short timeout; a failed report must never fail provisioning.
- The server must not depend on callbacks for anything.
- If you can find a reliable alternative that works from the device (for example encoding the event as a GET issued through IOS `copy http://.../event?... null:`), you may add it as a fallback, but treat it as optional and note it as unverified in the README.

### 6.5 Things I could not verify (no hardware here)

The exact IOS XE commands and behaviours above come from general knowledge of Cat9k ZTP, not from testing. Before implementing, check Cisco's published IOS XE "Zero-Touch Provisioning" and Guest Shell/`cli` module documentation and sample ZTP scripts if you have any access to them, and **flag any deviation in the README**. In particular verify: DHCP option 67 with an HTTP URL to a Python script, `install add file ... activate commit`, `verify /md5`, and how best to apply a config during ZTP. Design everything so these command strings are constants in one place and easy to change.

## 7. Repository layout

```
ztp/
  pyproject.toml            # metadata, requires-python >=3.9, dev tools only (pytest, ruff)
  README.md                 # user docs incl. dnsmasq setup (section 8)
  HANDOFF.md                # this file
  src/
    ztp/
      __init__.py           # __version__
      __main__.py           # python -m ztp
      cli.py                # argparse, startup validation, banner, main()
      server.py             # handler, endpoint routing, streaming, per-client state
      files.py              # served-file model: path, size, md5, sha256, version parsing
      templates/
        device_script.py.tmpl
  tests/
    test_server.py
    test_cli.py
    test_device_script.py
  scripts/
    build.sh                # builds dist/ztp.pyz
  .github/workflows/
    release.yml             # on tag: build and attach dist/ztp.pyz to the GitHub Release
```

Keep modules small. No frameworks. Type hints throughout. Entry point is `ztp.cli:main`.

## 8. Build and distribution

`scripts/build.sh` should produce `dist/ztp.pyz`:

```
python3 -m zipapp src -m "ztp.cli:main" -p "/usr/bin/env python3" -o dist/ztp.pyz
chmod +x dist/ztp.pyz
```

Check that it works: the template must be readable from inside the archive, `./dist/ztp.pyz --version` must work, and the pyz must run with **no site-packages and no network**. Test it with `python3 -I dist/ztp.pyz --version`.

The GitHub Actions workflow runs on version tags, builds the pyz (and may run tests first) and attaches it to the release. Nothing needs to be built on the target laptop.

## 9. README / user documentation (required deliverable)

The user (not this tool) configures dnsmasq, so the README must document it well. Include:

1. What the tool does, quick start with the exact command line, and how a device flows through it.
2. A **dnsmasq example** that gives Cisco devices their own DHCP range, selected by DHCP option 60 (Vendor Class Identifier), and points option 67 at `http://<laptop-ip>:<port>/ztp.py`. Example shape (adapt and verify):

   ```
   interface=<lan-interface>
   bind-interfaces
   dhcp-vendorclass=set:cisco,<VENDOR-CLASS-STRING>
   dhcp-range=tag:cisco,192.168.50.100,192.168.50.150,255.255.255.0,1h
   dhcp-option=tag:cisco,option:router,192.168.50.1
   dhcp-option=tag:cisco,67,"http://192.168.50.1:8080/ztp.py"
   dhcp-ignore=tag:!cisco
   ```

3. **How to find the real Vendor Class string.** I have not confirmed what string a Catalyst in ZTP state sends in option 60. (`ciscopnp` is seen in Cisco PnP, but don't assume.) Document how to find it: run dnsmasq with `--log-dhcp` (or `log-dhcp` in the config), power on a factory-reset device, and read the vendor class from the log. Note that `dhcp-vendorclass` matches by substring. Use a placeholder in the example until confirmed.
4. Using `dhcp-boot` is not a substitute: it sets the header boot file, not option 67. Say so.
5. TFTP is not needed for the HTTP flow; mention it is optional.
6. Firewall: allow the chosen HTTP port from the LAN (`ufw allow ...`) and DHCP/TFTP as needed.
7. The device must be in factory-default state (no startup-config) to enter ZTP. Show how to reset one.
8. Security notes: no authentication, no TLS, plain HTTP, intended only for an isolated provisioning LAN. The config file is served to anyone who can reach the port, so do not put secrets you can't afford to expose. Say this once, plainly.
9. Troubleshooting: what the log looks like at each stage and what a missing step means (e.g. no `/ztp.py` request means DHCP option 67 isn't reaching the device).
10. A **hardware validation checklist** (section 11) marked as not yet tested.

## 10. Testing

Run with `pytest` (dev only; the runtime stays dependency-free).

- **Server:** start on port 0 in a thread; use `http.client`/`urllib`. Cover: `/ztp.py` content and substitution; image streaming with correct `Content-Length` and bytes; config served; 404 for unknown paths and traversal attempts (`/image/../../etc/passwd`, encoded variants); concurrent downloads; aborted client mid-transfer is logged and doesn't crash the server; `/event` accepts valid JSON, rejects malformed with 400 and logs.
- **CLI:** missing files, unreadable files, port in use, `--version`, filename version parsing and override behaviour.
- **Device script:** `compile()` the rendered script; run its logic against a fake `cli` module to check the flow: skip image when version matches, install exactly once when it differs, abort on MD5 mismatch, abort on insufficient space, apply config, event failures don't break provisioning.
- **Packaging:** build the pyz in a test or CI step and run `--version` with `python3 -I`.

## 11. Hardware validation checklist (for the user, not you)

You cannot run these; list them in the README so the user can:

- [ ] Device in factory state requests DHCP and receives an address from the Cisco range and option 67.
- [ ] Device fetches `/ztp.py`; the log shows the request.
- [ ] Image downloads, MD5 verifies, install and reload happen.
- [ ] After the reload ZTP runs again, sees the target version, skips the image step.
- [ ] Config is fetched and applied, and survives a reload (`write memory` worked).
- [ ] Non-Cisco DHCP clients on the same LAN do **not** get a lease from the Cisco range.

## 12. Out of scope (do not build)

- Managing, generating, or validating dnsmasq/DHCP/TFTP configuration.
- Multiple images, per-device or per-serial config mapping, inventory, templating of the config file.
- Authentication, TLS/HTTPS, persistence, a web UI, a database.
- Python 2 / legacy IOS support; non-Catalyst or non-Cisco vendors.
- Third-party runtime dependencies.

## 13. Working style

- Start by reading Cisco's ZTP documentation if you can reach it, and sanity-check section 6.
- Build in this order: files model and CLI, server and logging, device-script template and tests, build script and workflow, README.
- Keep it simple. This is a small tool; resist adding features, config files or abstractions beyond what is specified.
- When something in this brief conflicts with what you find in Cisco's documentation, follow the documentation, and write the deviation and reason in the README under "Notes and deviations".