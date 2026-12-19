# EOS to Immich

Automatic backup from a Canon EOS camera to [Immich](https://immich.app), over your local Wi-Fi.

Phones back up their photos on their own; cameras usually don't, and the photos sit on the memory card until someone gets the card reader out. This software makes a Canon EOS camera behave a bit more like a phone. It runs on a server or an old laptop on your local network, pairs with the camera the same way the Canon phone app does, and copies new photos and videos to your Immich server when you switch the camera on. No Canon software or cloud service involved.

```mermaid
flowchart LR
    A[Canon EOS camera] -- Wi-Fi --> B[EOS to Immich]
    B -- original files --> C[Immich]
```

What it does:

- Copies new photos within a few seconds of the camera joining your network, including ones you take while it stays on.
- Uploads the original files (JPEG, RAW and/or video, your choice), optionally into an Immich album per day.
- Only reads from the camera. Nothing on the card is ever deleted or changed.
- Never wakes the camera up, and lets it go back to sleep about a minute after your last shot.
- Has a small web page for setup and status, so you don't need a terminal after starting it.

![The status page](.github/screenshot.png)

Status: early. It has been tested on an EOS 80D and Immich v3.4.2, in supervised runs. Long unattended use is still being tested.

## What you need

- A Canon EOS camera with Wi-Fi support (see [which cameras work](#which-cameras-work))
- An Immich server (tested with v3.4.2) and an account to upload to
- A computer that stays on, on the same network as the camera, with Linux and Docker. A home server, Raspberry Pi, an old laptop or NAS works well.

## Setup

1. Start the container on the server:

   ```sh
   git clone https://github.com/thrkll/eos-to-immich.git
   cd eos-to-immich
   docker build -t eos-to-immich .
   mkdir -p data photos
   docker run -d --name eos-to-immich --restart unless-stopped --network host \
     -v "$PWD/data:/data" -v "$PWD/photos:/downloads" eos-to-immich
   ```

2. Open http://eos-to-immich.local on your phone or laptop. If the name doesn't resolve on your network, use the server's IP address instead (for example http://192.168.1.20). If something else on the server already uses port 80, the page is on port 8765 instead (http://eos-to-immich.local:8765).

3. The page takes you through three steps:

   1️⃣ **Connect to Immich**: enter the Immich address and an API key (Account settings → API keys).

   2️⃣ **Pair the camera**: on the camera, go to Wi-Fi → Connect to smartphone and add a device on the same Wi-Fi network as the server. Accept when it asks to connect to *EOS-Immich*. Existing phone pairings are kept.

   3️⃣ **Pick what to back up**: just new photos or everything on the card, which file types, albums per day, and whether to delete the server's copy after upload to Immich.

After the setup, switching the camera on within reach of that network is enough.

The API key only needs the `asset.upload` permission. For albums per day, add `album.read`, `album.create` and `albumAsset.create`. It never needs permission to delete anything.

A few notes:

- The page has no password. Anyone on your local network can open it and change the settings.
- `--network host` is needed because the camera announces itself with multicast.
- The container starts as root only to open port 80, then switches to the owner of the `data` folder.
- Keep the `data` folder around, it holds the camera pairing.

## Which cameras work?

So far only the EOS 80D has actually been tested. Based on Canon's manuals, my expectations for other models:

| Cameras | Expectation |
|---|---|
| EOS 80D | Works |
| Wi-Fi models from 2015–2016 without Bluetooth (750D, 760D, 1300D, 5D Mark IV, 6D, 70D) | Probably works, they use the same connection as the 80D |
| Later models with Bluetooth, including EOS R (77D, 800D, 6D Mark II, 90D, 850D, M50, R, RP, R5, R6, R7, R8, R10, R50 and others) | Might work, but you may have to start the connection from the camera menu each time |
| EOS-1D X Mark III, EOS R3, PowerShot ZOOM | Probably not, they can't connect to a phone through a Wi-Fi network |

If you try it with another camera, it would be great to hear how it went, whether it worked or not. Please [open an issue](https://github.com/thrkll/eos-to-immich/issues) with the model and what happened. This command prints the relevant details (no addresses, identifiers or filenames):

```sh
docker exec eos-to-immich python3 eos_sync.py --compat-report --data-dir /data
```

## FAQ

**Can I delete photos from the card?** Yes, once they're in Immich. EOS to Immich never deletes anything on the camera.

**What happens when I'm away from home?** Nothing. The photos stay on the card and are backed up the next time the camera is on and connected to the server's network.

**Can I still use the Canon app on my phone?** Yes, the phone keeps its own pairing. The camera only talks to one of them at a time.

**Why did a photo end up in the wrong day's album?** Photos are dated by the camera's clock. If it's a few minutes off, a photo taken around midnight can land on the wrong day.

**I got a new camera.** Open Settings on the page and choose "Pair a different camera". After a new router, just set up the camera's smartphone connection again on the new network.

There are more answers on the web page. [REFERENCE.md](REFERENCE.md) covers running it without Docker, all options and what has been tested on hardware.

## Development

Python 3.9+ with no third-party dependencies. The tests use a simulated camera and Immich server:

```sh
python3 -m unittest discover -s tests -v
```

Issues, camera reports and pull requests are welcome.

Not affiliated with Canon or Immich.
