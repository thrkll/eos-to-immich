# Reference

You don't need this if you use the web page. It covers running `eos_sync.py` by hand and how it behaves.

## Building the image yourself

The published image is built from the `Dockerfile` for amd64, arm64 and armv7. To build your own, clone the repository, run `docker build -t eos-to-immich .`, and change `image:` in `docker-compose.yml` to `eos-to-immich`.

## Running without Docker

Python 3.10+, no dependencies.

```sh
python3 eos_sync.py --watch --dashboard-port 8765 --dashboard-bind auto
```

That's the same as the Docker image (which uses port 80). Without `--watch` it syncs once and exits, which is handy for testing:

```sh
python3 eos_sync.py --list --limit 20    # pair and list the 20 newest files
python3 eos_sync.py --backlog skip       # sync once, ignoring what's already on the card
```

The first run creates a client identity in `data/identity.json` and the camera asks you to accept *EOS-Immich*. Keep the `data` folder: losing it means pairing again.

## Options

| Option | |
|---|---|
| `--watch` | Keep running and sync whenever the camera joins the network |
| `--dashboard-port PORT` | Serve the web page (with `--watch`) |
| `--dashboard-bind auto` | Make the page reachable from the network as `eos-to-immich.local` (no password unless one is set on the page) |
| `--data-dir DIR` | Pairing, settings, catalog and API key (default `./data`) |
| `--output DIR` | Where originals are saved before upload (default `./downloads`) |
| `--include jpeg,raw,video` | What to copy (default all three; HEIF counts as jpeg) |
| `--backlog skip\|download` | What to do with photos already on the card the first time |
| `--immich-url URL` | Upload to this Immich server; the key goes in `DATA_DIR/immich-api-key` |
| `--immich-allow-http` | Allow a plain `http://` Immich address |
| `--immich-day-albums` | Add each photo to an album named after its date |
| `--delete-after-upload` | Delete the server's copy once Immich has the file |
| `--min-free-gb N` | Stop copying before free space drops below N GiB (default 2) |
| `--ip ADDR` | Camera address, if you have more than one Canon camera on the network |
| `--list`, `--file NAME`, `--limit N` | List only, fetch one file, or look at the N newest files |
| `--upload-only`, `--immich-check` | Skip the camera; upload, or just check the Immich connection |
| `--compat-report` | Print what the camera reported, for a compatibility report |

Settings saved from the web page live in `DATA_DIR/config.json`. Options given on the command line win over them.

The page password, if set, is a salted hash in `DATA_DIR/page-password`; delete the file to remove a forgotten password.

Immich behind HTTPS with your own certificate authority: mount the CA certificate into the container and point `SSL_CERT_FILE` at it, for example `environment: [SSL_CERT_FILE=/certs/my-ca.pem]` with `volumes: [./my-ca.pem:/certs/my-ca.pem:ro]` in `docker-compose.yml`.

## How syncing works

- The camera announces itself on the network (SSDP multicast) every time its Wi-Fi comes up. EOS to Immich only listens for that; it never contacts a camera that hasn't announced itself, so it can't wake it or keep it awake.
- After connecting it lists the card, copies anything new, and uploads it. Then it keeps checking for new shots every 5 seconds, and closes the connection after a minute without one so the camera can sleep.
- Files are written to a `.part` file, checked against the size the camera reported, and only then renamed. An interrupted copy starts over next time.
- A file counts as uploaded only when Immich confirms it, or already has a file with the same checksum. With `--delete-after-upload`, the server's copy is deleted only after Immich confirms it has the file.
- The camera is recognised by its network ID rather than its address, so a new IP from the router is fine.
- Only one process can use a data folder at a time.

Only these camera operations are used: OpenSession, CloseSession, GetStorageIDs, GetObjectHandles, GetObjectInfo and GetObject, plus GetDeviceInfo and GetStorageInfo once per session for the model, firmware and card space. Those two are optional: if a camera doesn't support them, the page just shows less. The serial number in GetDeviceInfo is never read. Nothing on the card is ever written to.

## Tested on hardware

All with a Canon EOS 80D and Immich v3.4.2, in supervised runs:

- Pairing from Linux, and reconnecting after power cycles and half-press wakes
- Copying JPEG, CR2 and MP4 (up to 809 MiB), with a one-minute auto power-off
- Copying shots while the camera stays on, and noticing when it's switched off
- Upload, albums per day and deleting the server's copy afterwards
- Setup from the web page in Docker, with an existing pairing

Not tested yet: other cameras, MOV and HEIF files, files over 4 GiB, pairing a camera for the first time from the web page, long unattended runs, the arm images and restarts after a reboot.
