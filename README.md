<p align="center"><img src="web/icon-180.png" width="88" alt=""></p>

<h1 align="center">EOS to Immich</h1>

<p align="center"><b>Switch your camera on at home. Your photos show up in Immich.</b></p>

Your phone backs up every photo by itself. Your "real" camera doesn't, so its photos sit on a memory card until you remember the card reader. EOS to Immich fixes that for Canon EOS cameras. It pairs with the camera like a phone would, and copies every new photo and video to your own [Immich](https://immich.app) server over your home Wi-Fi. No cables, no Canon software, no cloud.

```mermaid
flowchart LR
    camera["Canon EOS<br/><small>switched on at home</small>"]
    bridge["EOS to Immich<br/><small>on a computer at home</small>"]
    immich["Immich<br/><small>your photo library</small>"]
    phone["Phone or laptop<br/><small>setup and status page</small>"]
    camera -- "home Wi-Fi" --> bridge
    bridge -- "original files" --> immich
    phone -.-> bridge
```

- **Hands-free.** Switch the camera on at home and new photos arrive a few seconds later, also while you keep shooting.
- **Originals.** JPEG, RAW and video, with all their details. You pick which.
- **Never touches your card.** It only reads. Nothing on the camera is deleted or changed.
- **Easy on the battery.** It never wakes the camera, and lets it sleep a minute after your last shot.
- **Set up from your phone.** A small web page walks you through it and shows what's going on.

> **Status:** early, and tested on one camera (EOS 80D) with Immich v3.4.2. It works in supervised use; long unattended runs are still being tested. Feedback is very welcome.

## What you need

- **A Canon EOS camera with Wi-Fi.** See [which cameras work](#which-cameras-work).
- **An Immich server** and an account to upload to.
- **A computer that stays on at home**, running Linux and Docker, on the same network as the camera. A home server or NAS is ideal.
- **About five minutes.**

## Set it up

**1. Start it** on the computer that stays on:

```sh
git clone https://github.com/thrkll/eos-to-immich.git
cd eos-to-immich
docker build -t eos-to-immich .
mkdir -p data photos
docker run -d --name eos-to-immich --restart unless-stopped --network host \
  -v "$PWD/data:/data" -v "$PWD/photos:/downloads" eos-to-immich
```

**2. Open [http://eos-to-immich.local](http://eos-to-immich.local)** on your phone or laptop. If that name doesn't work on your network, use the computer's address instead, such as `http://192.168.1.20`.

**3. Follow the three steps on the page:**

| Step | What you do |
|---|---|
| **Connect to Immich** | Paste your Immich address and an API key (Immich → Account settings → API keys). |
| **Connect the camera** | On the camera: Wi-Fi → Connect to smartphone → add a device on your home Wi-Fi. Choose OK when it asks to connect to *EOS-Immich*. Phones you already paired are kept. |
| **Choose what to back up** | Only new photos or the whole card. JPEG, RAW, videos. Albums per day. Whether to free up space on the server after upload. |

That's it. Next time you switch the camera on at home, your photos go to Immich.

**The API key only needs `asset.upload`.** Add `album.read`, `album.create` and `albumAsset.create` if you want albums per day. It never needs permission to delete or change anything.

**Good to know**
- The page has no password: anyone on your home network can open it.
- Host networking is required, because the camera announces itself with multicast.
- The container starts as root only to open port 80, then runs as the owner of the `data` folder.
- Keep `data/`. It holds the camera pairing.

## Which cameras work?

Only the **EOS 80D** has been tested so far. Going by Canon's manuals, this is what we expect:

| Cameras | Expectation |
|---|---|
| EOS 80D | ✅ Tested and working |
| Wi-Fi EOS cameras from 2015–2016 without Bluetooth, such as the 750D, 760D, 1300D, 5D Mark IV, 6D and 70D | Likely to work: the same smartphone connection as the 80D |
| Later cameras with Bluetooth, including EOS R: 77D, 800D, 6D Mark II, 90D, 850D, M50, R, RP, R5, R6, R7, R8, R10, R50 and others | Might work, but may need you to start the connection from the camera menu each time |
| EOS-1D X Mark III, EOS R3, PowerShot ZOOM | Unlikely: no smartphone connection through home Wi-Fi |

**Tried it on your camera? Please tell us, whether it worked or not.** [Open an issue](https://github.com/thrkll/eos-to-immich/issues) with the model and what happened. This prints the useful details, without addresses, identifiers or filenames:

```sh
docker exec eos-to-immich python3 eos_sync.py --compat-report --data-dir /data
```

## Questions

**Can I delete photos from the card?** Yes, once they're in Immich. EOS to Immich never deletes anything from the camera.

**What happens while I'm away?** Nothing. Photos stay on the card and are backed up when you're home and switch the camera on.

**Can I still use the Canon app?** Yes. Your phone keeps its own pairing; the camera talks to one at a time.

**Why is a photo in the wrong day's album?** Photos are dated by the camera's clock. If it's a few minutes off, a shot taken near midnight lands on the wrong day.

More answers are on the page itself. Every command-line option, how syncing works and the hardware test record are in [REFERENCE.md](REFERENCE.md).

## Development

Plain Python 3.9+, no dependencies. The tests run against a simulated camera and Immich server:

```sh
python3 -m unittest discover -s tests -v
```

Bug reports, camera reports and pull requests are all welcome.

---

<sub>A small independent project, not affiliated with Canon or Immich. [MIT License](LICENSE).</sub>
