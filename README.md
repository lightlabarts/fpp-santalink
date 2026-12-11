# SantaLink Mailbox & BOCA

**v0.2.0-rc.1 — experimental bench-test release. Disabled by default. Hardware acceptance is not complete.**

SantaLink adds a mailbox device companion to FPP. Your experience server coordinates the guest flow and artwork; this plugin owns the anonymous input outbox, durable ticket queue and explicitly activated BOCA/FPP playback paths. Existing UltraSkelly, ElevenLabs, microphone, audio/lip sync and globe/twinkle helpers stay unchanged.

## Normal FPP installation

Use the Plugin Manager's custom plugin URL:

`https://raw.githubusercontent.com/lightlabarts/fpp-santalink/main/pluginInfo.json`

Install prepares only private plugin data and its silent `SantaLink-Welcome.mp4` fallback. It never enables paper output, starts video playback, changes GPIO bindings, inserts playlists or restarts fppd. Existing unowned media is neither overwritten nor deleted. Update/reinstall preserves the token, instance identity and spool. Normal uninstall retains unreadable/uncertain output evidence instead of silently deleting it.

The FPP status/help pages show the actual worker mode. JavaScript is bundled and loaded through FPP's same-origin file route; there are no CDN dependencies or CSP relaxations.

## Three device modes

| Mode | Selection | Behavior |
|---|---|---|
| Qualification hold | Default lifecycle startup, after operator enables own worker | No USB transport; accepts held SVG jobs only |
| Proof | Explicit `--proof` | Writes inert SVG artwork; never paper |
| USB bench print | Explicit `--bench-print` plus a private qualified profile | Enables the serial, single-ticket BOCA path |

Installing, changing `settings.json` or sending HTTP cannot select bench printing. `--proof` and `--bench-print` are mutually exclusive. A profile must identify the exact device, firmware/status qualification, stock/DPI and presenter qualification. Example profiles deliberately fail qualification. Hardware/permission/readback assumptions must be verified on the actual Pi and printer.

## Connect and prepare BOCA

1. Connect its own supply, USB and intended stock to the mailbox Pi.
2. Run `python3 commissioning.py` in the plugin directory. This reads USB metadata only: no device open, bytes sent, recording or actuation.
3. Create private `plugindata/fpp-santalink/printer-profile.json`, mode `0600`, owned by the worker user. Start from `printer-profile.example.json`. Do not commit it or invent qualification values.
4. Verify self-test firmware/DPI, loaded dimensions/feed orientation, USB identity, configured status mode, physical artwork and printed/presented/removed evidence. No firmware/status-mode/retract commands are installed automatically.
5. Stop this plugin's hold/proof worker before explicitly starting the bench worker:

```sh
python3 pluginctl.py stop --media /home/fpp/media
python3 device_service.py --data /home/fpp/media/plugindata/fpp-santalink --bench-print
```

This last command can make paper when qualified jobs arrive. Run it only for an authorized bench session. It does not start or change Santa. The worker drops root to its own data owner. If that user cannot access `/dev/usb/lpN`, output stays held; the plugin does not grant broad device permissions.

For a fictional proof session instead:

```sh
python3 pluginctl.py start --proof --media /home/fpp/media
```

## Native FPP playback

`playbackctl.py --config <private playback.json>` is a **read-only plan**. Use `playback.example.json` as the field checklist. Actual playback requires explicit `--activate --data <own private data>` plus enabled/display/silent-asset qualification flags. Its verified PID/lock allows update, pre-stop and uninstall to stop only this playback worker.

The adapter uses native POST `Play Media` / `Stop Media Slot` commands in a dedicated background slot and explicit HDMI output. It requires exact media readback before later writes, refuses another owner's media, never changes global volume or playlists, and falls back only in its own slot. Stalled frames count as a failed stream. Recovery is debounced; an ambiguous command is never blindly repeated. Decode quality, connector ownership, glass latency and network-loss fallback must pass on the actual mailbox screen.

## API

The worker listens only at `127.0.0.1:3471`. Only `GET /health` is unauthenticated; all other routes require its private Bearer token. The fixed FPP gateway is:

`plugin.php?plugin=fpp-santalink&page=gateway.php&nopage=1&action=...`

The coordinator uses `X-SantaLink-Token`, allowing a separate FPP Basic-auth header when needed. Browser controls use a short-lived same-origin nonce. Tokens are never printed into HTML, URLs or logs. There is no generic proxy, arbitrary shell endpoint, remote enable action or clear-unknown action.

| Gateway action | Method | Device route |
|---|---|---|
| `status` | GET | `/status` |
| `events&after=N` | GET | `/events?after=N` |
| `submit_job` | POST JSON | `/jobs` |
| `cancel_job&id=...` | POST | `/jobs/<id>/cancel` |
| `proof&id=...` | GET | `/proofs/<id>.svg` |
| `purge` | POST, operator UI only | `/purge` |

Jobs contain `id`, `format`, `payload_b64` and `sha256`:

- `proof_svg`: inert SVG with a strict allowlist, max 512000 bytes. Optional proof mode writes exactly one artifact per ID/digest; hold mode stores it without rendering.
- `fgl_bitmap`: strict positioned 1-bit BMP/FGL framing, accepted only in bench mode. Optional integer `valid_for_seconds` is 1–10 (default 5), measured by the device's monotonic clock from request receipt. Only definitely unsent identical jobs can renew that authorization.

Status returns opaque IDs, digest, format, state, fixed reason/evidence fields and device instance identity, never artwork or a name field. ID/digest conflicts are rejected. A cancelled or ambiguous job cannot be revived by repeating delivery.

Named FPP commands **SantaLink Button Arrival** and **SantaLink Letter Arrival** append anonymous events. FPP remains GPIO owner; bindings/debounce are assigned only at staging. Events expire for consumption after 10 seconds and cannot approve a certificate or take over an active family scene.

## Output integrity

The worker atomically persists submission intent and an exclusive presenter lease before the first ticket byte. Cancellation or authorization expiry before that commit prevents a send. Once sending may have begun, partial writes, disconnects, timeouts or crashes become durable unknown output; there is no blind retry.

Printed ACK, presented output and removed output are distinct. Only removal for the exact lease holder releases the presenter. A timeout, quiet conversation, restart or purge cannot release it. In-flight/printed/presented jobs recover as unknown after restart; queued jobs recover held, never replayed. The existing USB implementation is single-session and has no retract command.

**Current limitation:** if a presented-only session reaches its evidence timeout without removal, its durable lease stays held. Status-mode behavior and any safe continuing-removal monitor must be qualified before unattended public operation. Unknown output has no automatic administrative clear endpoint.

## Privacy and validation

No camera/microphone access, audio recording or transcript ingestion occurs in this plugin. Visitor artwork is purged on a 24-hour retention schedule while running; opaque issuance/digest/status evidence remains. Existing Santa retention is untouched. Private printer profiles stay local. Only this repository's code, tests, example profiles and anonymous fallback asset are published.

Tests use fake transports/USB adapters and loopback HTTP. They do not open physical printers or contact a live FPP/Santa system. On another development machine/CI, set `SANTALINK_QA_DIR` and `SANTALINK_ARTIFACT_DIR` to existing temporary parent directories before `python3 -m unittest discover -s tests -v`. The GitHub workflow does this automatically.

Passing automated tests is not physical acceptance. Read-only FPP 10.5 command/output capability was verified, but no live playback or BOCA test is represented as completed.

License: GPL-3.0-or-later. See `LICENSE`.

### FPP 10.5 lifecycle shell compatibility

The lifecycle hooks run with Bash because FPP's own `scripts/common` uses Bash features, including process substitution. They load that legacy environment before applying their own strict error options. The install/upgrade remains disabled by default, and the start/stop hooks still operate only on this plugin's verified processes. A regression harness executes all five hooks against a Bash-specific common fixture; it opens no USB device or live FPP connection.
