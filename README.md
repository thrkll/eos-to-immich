# EOS to Immich

Automatic wireless backup from a Canon EOS camera to your self-hosted Immich library.

**Turn on your camera at home. Your photos and videos appear in Immich.**

No cables for routine transfers. No Canon software. No custom firmware. No third-party cloud service.

> **Status:** early release, tested on one camera (Canon EOS 80D) with Immich v3.4.2. Setup from the browser, automatic copying while the camera is on, upload to Immich and freeing space after upload all work in supervised runs on that camera. Long unattended runs are not tested yet. Other cameras: see [Camera compatibility](#camera-compatibility).

## How it works

You run EOS to Immich on a computer that stays on at home, on the same network as your camera: a home server, a NAS that runs Docker or a Raspberry Pi. You pair the camera with it once, the way you would pair a phone. After that:

1. You come home and switch the camera on (or half-press the shutter button). The camera joins your Wi-Fi.
2. EOS to Immich notices, connects and copies the new photos and videos, the original files. It also copies shots you take while the camera stays on, a few seconds after each one.
3. It uploads them to Immich and, if you like, removes its own copy once Immich has the file.
4. About a minute after your last shot it lets go, so the camera can switch itself off as usual.

It only ever reads from the camera: nothing on the memory card is deleted or changed. Nothing goes through a cloud service. A web page on your network shows what is happening and holds the settings.

## Quick start (Docker)

You need: Docker on a Linux computer on your home network, an Immich server, and a Canon camera with Wi-Fi.

```sh
git clone https://github.com/thrkll/eos-to-immich.git
cd eos-to-immich
docker build -t eos-to-immich .
mkdir -p data photos
docker run -d --name eos-to-immich --restart unless-stopped --network host \
  -v "$PWD/data:/data" -v "$PWD/photos:/downloads" eos-to-immich
```

Then open **http://eos-to-immich.local** on a phone or computer on the same network (or the server's address, such as http://192.168.1.20, if that name does not work on your network). The page walks you through three steps:

1. **Connect to Immich.** Paste the address of your Immich server and an API key. The key needs only permission to upload (and three album permissions if you want an album per day); never permission to delete.
2. **Connect the camera.** On the camera: Wi-Fi function → Connect to smartphone → add a device on your home Wi-Fi network. When the camera asks to connect to *EOS-Immich*, choose OK. Phones you have already paired are kept.
3. **Choose what to back up:** only new photos or everything on the card; JPEG, RAW and videos; an album per day; and whether to free up space on the server after upload.

That's it. Bookmark the page or add it to your home screen to check on it later. The page has no password: anyone on your home network can open it and change the settings.

The container needs host networking: the camera announces itself with multicast, which a bridged container does not receive. It starts as root only to open port 80, then runs as the owner of the `data` folder. Photos land in `photos/` until Immich has them.

## Camera compatibility

| Model | Status |
|---|---|
| Canon EOS 80D | Tested on physical hardware: pairing (including first-time pairing from Linux), reconnection after a power cycle, metadata enumeration, original JPEG, CR2 and MP4 transfer (MP4 up to 809 MiB), and operation with one-minute auto power-off. |
| Other Canon EOS models | Untested. See below. |

MOV downloads, HEIF (`.HIF`) files and files larger than 4 GiB are untested.

Other Canon cameras that can connect to a smartphone (Camera Connect) through a home Wi-Fi network may work, but none has been tested. Canon's manuals suggest that Wi-Fi models from the same period as the 80D (for example the 750D, 1300D and 5D Mark IV) use the same connection steps. Most later models, including EOS R bodies, offer the home-network route under "Switch network" or "Advanced connection". They may need changes here, and may not reconnect by themselves when they wake up. Some models (EOS-1D X Mark III, EOS R3, PowerShot ZOOM) do not document a home-network smartphone connection at all.

If you try another model, run `python3 eos_sync.py --compat-report` (or `docker exec <container> python3 eos_sync.py --compat-report --data-dir /data`) after a session. It prints the name the camera reports, the Canon services it announces on the network, the file types on its card and how the last session went, without addresses, identifiers or filenames. Please open an issue with that output, the firmware version and what happened: pairing, listing, downloading, and whether it reconnected after waking. The camera name is the one set on the camera, so edit it out if you renamed it. Files of a type that is not copied (such as Cinema RAW Light `.CRM`) are counted under Technical details on the page.

## Command line

Everything the page does can also be done from the command line, without Docker. `eos_sync.py` needs Python 3.9+ and no third-party packages. It runs once by default; `--watch` keeps it running (see below).

### Pair the camera (first run)

1. On the camera, set up a new smartphone connection on your home Wi-Fi, using an unused profile so existing phone pairings are kept, and leave it waiting for the smartphone.
2. From the server, with no phone app or other PTP/IP client connected:

```sh
python3 eos_sync.py --limit 20 --list
```

No IP address is needed. eos_sync waits up to 3 minutes for the camera to announce itself on the network (as it does for the phone app), connects to it and remembers it in `data/camera.json`. It recognises the camera by its network announcement, not its address, so a camera that gets a new address from the router is still found; no router reservation is needed. The first Canon camera announcing itself in smartphone mode is adopted, so with several Canon cameras on the network, give the right one's address once with `--ip`. The server must be on the same network as the camera (see [Watch mode](#watch-mode-experimental)). Checked with the EOS 80D (2026-12-17): with no `--ip` and no saved camera, a half-press was found and the camera listed; watch mode then synced at the remembered address and on a half-press wake. Following a changed address and pairing a new camera this way are tested in simulation only.

On the first run a random client identity is created in `./data/identity.json` (change the location with `--data-dir`). Approve the connection on the camera within 60 seconds. Later runs reuse the saved identity and need no approval. Keep the data directory: losing `identity.json` means pairing again. It is private and must not be committed.

To keep an identity that is already paired, pass it once on the first run: `--guid EXISTING_GUID --name EXISTING_NAME`. After that, a different `--guid` or `--name` is refused rather than silently replacing the saved pairing.

### Download

Download one known file into a test directory:

```sh
python3 eos_sync.py --limit 20 --file IMG_0001.JPG --output ./downloads
```

Substitute a filename from the listing.

To choose which photos are downloaded, use `--photo-format jpeg`, `raw` (CR2/CR3) or `both` (the default). Videos are always included, and `--file` downloads the named file whatever this setting is. With `both`, a RAW+JPEG shot becomes two separate assets in Immich.

Omitting `--limit` scans the whole card. Numeric handles are not guaranteed chronological. Avoid committing downloads, logs, state or secrets.

### Media already on the card

The first whole-card run (no `--list`, `--file` or `--limit`) needs a decision about what is already on the card, given once with `--backlog`:

- `--backlog skip`: record everything now on the card as existing, download none of it, and from then on download only shots taken later. This run still reads every file's details once (about 2 minutes for 5,587 files on an EOS 80D). Originals already downloaded keep their state.
- `--backlog download`: download everything on the card.

The decision is remembered in `data/state.sqlite3`. A later run with `--backlog download` also fetches what was skipped. Without a decision, a whole-card run stops before contacting the camera. A skipped file is recorded by camera folder, name, size and capture date; a different file with the same name (after the camera's file numbering wraps) is a new file and is downloaded.

### Later scans

After a full scan, later sessions skip re-reading the details of files they already know (cached by PTP handle in `data/state.sqlite3`), so a session with nothing new takes seconds instead of minutes (under 1 second for 5,599 files on an EOS 80D, 2026-12-15). Handles are not trusted blindly:

- Each session re-reads the 8 newest known handles and 8 random others. If any now describes a different file (for example after a card swap or reformat), the cache is dropped and every file is read again.
- A file is never downloaded on cached details alone: its details are read again just before the download.
- Every file is read again at least once a week, and after any mismatch.
- If a file known from an earlier session is gone (deleted in the camera, or a different card), every file is read again in that session.
- Files on a different card were not on the card at setup, so with `--backlog skip` they are downloaded as new.

How downloads are kept safe:

- Each original is streamed to a `.part` file, flushed to disk, checked against the camera's reported size, then published atomically under `OUTPUT/<storage>-<folder>/<YYYYMMDD>/<filename>`. A failed transfer leaves its `.part` file and is retried from the start on the next run.
- `data/state.sqlite3` records every downloaded original (camera location, name, size, capture date, SHA-256 and local path). Later runs skip recorded files, even if you have since moved them out of the output folder.
- Existing files are never overwritten. An identical file already at the target path is adopted. If a different file is there, the new original is saved beside it as `<name>~<sha8>.<ext>` and a warning is printed.
- Downloading stops cleanly, and the camera session is closed, if free space under the output folder would drop below `--min-free-gb` (default 2).
- Ctrl-C or SIGTERM stops the run cleanly (exit code 130): an interrupted download keeps its `.part` file, is recorded as `interrupted`, and is retried on the next run.
- The camera refuses new connections for about 15 seconds after a session ends (measured 14–17 s on an EOS 80D). Wait before running again.

### Upload to Immich

Checked against the API of Immich v3.4.2. Create an API key in Immich (Account settings → API keys) with the `asset.upload` permission. Store it in the data directory, readable only by you, without putting it in your shell history:

```sh
(umask 077; read -rsp 'Immich API key: ' KEY; echo; printf '%s\n' "$KEY" > data/immich-api-key)
```

Check the connection and key without uploading anything:

```sh
python3 eos_sync.py --immich-url https://photos.example.com --immich-check
```

Download from the camera, then upload new originals after the camera session has closed:

```sh
python3 eos_sync.py --output ./downloads --immich-url https://photos.example.com
```

Use `--upload-only` to retry pending uploads without contacting the camera. How uploads work:

- Each staged original is re-hashed and must match its download checksum before upload. It is streamed from disk with its SHA-1 so Immich can detect duplicates.
- A file Immich already has (checked by SHA-1 first) is recorded as `duplicate` and not uploaded again. Successful uploads record the Immich asset ID in `data/state.sqlite3`.
- Network errors, timeouts and HTTP 5xx are retried with backoff; a file that still fails stays pending for the next run, and the remaining files are still tried. If Immich itself is unreachable, the pass stops at once and leaves the remaining files pending, instead of retrying each one. A rejected or invalid key stops the upload pass. A lost response is reconciled by Immich's checksum duplicate detection on retry.
- Staged originals are never deleted. The upload runs after the camera session is closed, and even if the camera step failed.
- The capture time sent to Immich comes from the camera. Without a time zone it is taken to be the server's local time; Immich normally prefers the time embedded in the file.
- HTTPS certificates are verified. Plain `http://` URLs are refused unless `--immich-allow-http` is given, for a trusted LAN only. The API key is never logged.

#### Albums per day (optional)

By default uploads only appear in the Immich timeline. Add `--immich-day-albums` to also put each original into an album named after its capture date, such as `2026-12-13`. The date comes from the camera's clock. The key then also needs the `album.read`, `album.create` and `albumAsset.create` permissions.

- The album is one of your own albums with exactly that name, or is created on first use. Its ID is remembered in `data/state.sqlite3`, so later photos from that day still go into it if you rename it. If you delete it, a new album is created for that day's next new photos. Photos already in it, or that you removed from it, are left alone.
- Turning the option on also files originals uploaded earlier by this tool.
- If adding to an album fails, the upload itself still counts. The album step is retried on the next run, and the run exits with code 1.

#### Free space after upload (optional)

Originals stay on this server after upload unless you add `--delete-after-upload`. With it, each upload pass then deletes the local copy of every uploaded original that Immich confirms it has: the file is hashed again, and Immich must report an asset with exactly those bytes that is not in its trash. Anything Immich does not confirm is kept and checked again on the next pass. The record stays in `data/state.sqlite3`, so the photo is not downloaded from the camera again. Files on the camera are never deleted. This needs no extra Immich permission (it uses the same duplicate check as uploading). Simulated tests only; the confirmation answer was checked read-only against Immich v3.4.2.

#### Immich API key permissions

Give the key only what it needs. It never needs permission to delete, edit or download assets in Immich.

| Feature | Permissions |
|---|---|
| Upload (required) | `asset.upload` |
| Albums per day (optional) | `album.read`, `album.create`, `albumAsset.create` |

### Saved settings

Settings can be saved in `data/config.json` instead of being given as options each time; an option given on the command line wins (each yes/no option also has a `--no-` form). Example:

```json
{
  "immich_url": "http://127.0.0.1:2283",
  "immich_allow_http": true,
  "immich_day_albums": true,
  "photo_format": "both",
  "delete_after_upload": true,
  "output": "/downloads"
}
```

Also accepted: `min_free_gb`. Unknown settings or wrong types stop the program with an error instead of being ignored. The API key is not stored here but in `data/immich-api-key`.

## Watch mode (experimental)

Three hardware runs so far (EOS 80D). The first two found two trigger bugs (a re-announcement loop, then missed off/on and half-press wakes). With the current rule, a power-on, an off/on and a half-press wake each gave exactly one sync, the camera's own re-announcements were ignored, it slept normally, and SIGTERM gave exit code 130. A fourth run downloaded 3 new RAW+JPEG shots on a power-on wake, uploaded them and added them to the day's album. With the scan cache and `--backlog skip` (no `--limit`), a wake after new shots read 22 of 5,605 files' details and transferred only the 3 new shots. Long unattended runs are not tested yet.

```sh
python3 eos_sync.py --watch --output ./downloads --immich-url https://photos.example.com
```

Watch mode keeps running and syncs every time the camera's Wi-Fi comes on (switching it on, or waking it with a half-press):

- It only listens. In smartphone mode the camera announces itself on the LAN (UPnP SSDP, UDP multicast to port 1900) each time its Wi-Fi comes up. Nothing is sent to the camera until it does, so watch mode cannot keep it awake. The host must receive that multicast: allow inbound UDP 1900 from the camera in any firewall, and use host networking in a container.
- Each wake gets one session: wait 3 seconds, download, close the session, then run the Immich upload pass (if `--immich-url` is given). A wake is an announcement that follows the camera's sign-off message; repeats within the same wake are ignored. The camera also re-announces itself 11–20 seconds after every session ends (seen on the 80D), which looks exactly like a wake, so the first wake within 25 seconds after a completed session is not synced. A side effect: if you wake the camera within those 25 seconds, the new shots wait for the next wake.
- An announcement after 2 minutes without hearing from the camera also counts as a wake, even without a sign-off first. Coming back into Wi-Fi range has not been tested on the camera; this rule is there so that a lost or missing sign-off does not hold back the trip's shots until the next wake.
- After each sync the session stays open while the camera is in use: the file list is read again every 5 seconds, and each new shot is downloaded (and uploaded) a few seconds after it is taken. After 60 seconds without a new shot the session is closed, so the camera can sleep; this checking keeps the camera awake while it runs (seen on the 80D), so a camera left on stays awake about a minute longer than without it. The camera announces nothing when a photo is taken (no PTP events in smartphone mode on the 80D), which is why the list is polled. A camera switched off while being watched is noticed within 10 seconds.
- If the camera disappears mid-download (out of range, battery), the session times out after 60 seconds without data. The partial file is kept as `.part`, and the file is downloaded again from the start on a later wake.
- When you come home, the camera has to be on (or woken with a half-press) with its Wi-Fi connected for anything to happen; watch mode cannot wake it.
- A failed connection is retried at most 3 times per wake, at least 20 seconds apart (the camera refuses new sessions for about 15 seconds after one ends). After that it waits for the next wake.
- On start it tries once straight away at the remembered address, in case the camera is already awake. With no remembered camera it waits for the first Canon camera to announce itself in smartphone mode, and it follows the camera to a new address when the router changes it.
- `--ip` is optional in every mode: without it the camera is found from its announcement and remembered in `DATA_DIR/camera.json`, which contains a hardware identifier of the camera and is private.
- Only one process at a time can use a data directory (`DATA_DIR/lock`), in watch and one-shot mode alike.
- Ctrl-C or SIGTERM stops it cleanly with exit code 130, as in one-shot mode.
- A first full scan reads every file's details on the card (about 2 minutes for 5,587 files on an EOS 80D); later wakes read only new files and a few spot checks (see [Later scans](#later-scans)). Watch mode needs the `--backlog` decision too. Shooting while a session is open worked normally on the 80D.

### Web page (optional)

```sh
python3 eos_sync.py --watch --dashboard-port 8765
```

With `--dashboard-port`, watch mode also serves the setup and status page at `http://127.0.0.1:8765/`. Until setup is finished it shows the three setup steps; then it shows whether your photos are backed up, the camera's state, recent activity, totals, questions and answers, and technical details, with the settings on a separate screen. Opening the page never contacts the camera: it shows what the sync process last recorded. Settings changed on the page are saved in `DATA_DIR/config.json`; options given on the command line take precedence and are shown as fixed.

By default the page is only reachable on the computer itself. Add `--dashboard-bind auto` (or a LAN address) to open it from other devices on the network; the page is then also announced as `eos-to-immich.local` (mDNS). There is no password: anyone on the network can open it and change the settings. It refuses requests for other host names and changes from other sites, and it never shows the Immich API key. With `--dashboard-port 80` the address needs no port; port 80 needs root, which eos_sync gives up right after opening the port (it falls back to 8765 if it cannot).

## Docker

The image runs the same single process. Its default command is watch mode with the page on port 80 for the whole network:

```
--watch --data-dir /data --output /downloads --dashboard-port 80 --dashboard-bind auto
```

See [Quick start](#quick-start-docker) for the `docker run` line. Notes:

- Use host networking (`--network host`): the camera's announcements are multicast, which a bridged container does not receive, and the page's `.local` name is announced the same way.
- The process starts as root only to open port 80, then switches to the owner of the folder mounted at `/data`, so downloads and state stay owned by you. Passing `--user` works too, but then port 80 cannot be opened and the page is on port 8765.
- Arguments after the image name replace the default command, for example `eos-to-immich --watch --data-dir /data --output /downloads --immich-url http://127.0.0.1:2283 --immich-allow-http` to configure it without the page.
- `docker stop` ends the process cleanly (exit code 130); unfinished downloads and uploads are retried on the next start. `docker logs -f eos-to-immich` shows the log.

Checked with the EOS 80D (2026-12-16 and 17, Ubuntu, Docker, Immich 3.4.2 test account): a first run in the container with a new data folder (keeping the existing camera pairing) was set up from the page, wakes were detected inside the container, new shots were downloaded, uploaded, added to their day album and removed from the server afterwards, files were owned by the host user, and `docker stop` exited with 130. Not yet tested: pairing a camera for the first time from the page (first-time pairing itself was tested from the command line), Docker Compose, restart after a host reboot, other Linux distributions, a NAS.

## Development

Run the simulated camera and Immich tests (no camera or server needed):

```sh
python3 -m unittest discover -s tests -v
```

Independent community project; not affiliated with Canon or Immich. Released under the MIT License (see `LICENSE`).
