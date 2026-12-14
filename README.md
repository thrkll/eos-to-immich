# EOS to Immich

Automatic wireless backup from a Canon EOS camera to your self-hosted Immich library.

**Turn on your camera at home. Your photos and videos appear in Immich.**

No cables for routine transfers. No Canon software. No custom firmware. No third-party cloud service.

> **Development status:** Hardware-tested camera downloader; automatic background synchronization, Immich uploads and web dashboard are planned, not implemented. This is not yet an install-and-forget release.

## How it will work

1. Pair the camera once in smartphone Wi-Fi mode using the service's persistent identity.
2. When the camera becomes reachable on your home network, download new originals to durable local staging storage.
3. Verify and upload files to Immich using its supported API. Retry failures without losing originals.
4. Close the camera session when finished. Check progress in a small browser-based status dashboard.

Local-folder-only operation is retained as a useful fallback and test mode. Files on the camera are never deleted or modified by this service.

## Camera compatibility

| Model | Status |
|---|---|
| Canon EOS 80D | Tested on physical hardware: pairing, reconnection, metadata enumeration, original MP4 transfer and operation with one-minute auto power-off. |
| Other Canon EOS models | Untested; contributions and hardware reports welcome once the project is public. |

JPEG and CR2 metadata have been observed; separate verified downloads of each type and MOV downloads are still required.

## Run the existing prototype

The initial repository includes the previously tested `eos_sync.py` and `Dockerfile`. Python 3.9+; no third-party packages are needed for this prototype. This is a one-shot **local downloader**, not an Immich uploader or daemon.

From a terminal on the Linux server, with the camera on and reachable:

```sh
python3 eos_sync.py --help
python3 eos_sync.py --ip CAMERA_IP --guid YOUR_EXISTING_GUID --name EOS-Sync --limit 20 --list
```

Replace the placeholders; `--ip` and `--guid` are required. The existing development pairing's GUID and name can be reused; keep them in an untracked local file, not in source control. Use a different persistent identity for new installations. Do not run the old PowerShell client, phone app or another PTP/IP client at the same time. A new pairing requires approval on the camera; the complete Python first-time setup still needs a hardware test.

Download one known file into a private test directory:

```sh
python3 eos_sync.py --ip CAMERA_IP --guid YOUR_EXISTING_GUID --name EOS-Sync --limit 200 --file MVI_0066.MP4 --output ./downloads
```

The example filename comes from the test card; substitute a file on your own card. Numeric handles are not guaranteed chronological. Omit `--limit` only when a full scan is intended. Avoid committing downloads, logs, state or secrets.

## Planned deployment

One small Python process, one optional Docker container, persistent state/staging volume, an Immich API key, and an optional local-network status page. Direct uploads are the primary integration. External libraries and plain directories are alternatives. Configuration and container image publishing are not implemented yet.

## Development

Run the simulated-camera tests (no camera needed):

```sh
python3 -m unittest discover -s tests -v
```

Independent community project; not affiliated with Canon or Immich. License to be selected by the maintainer before public release.
