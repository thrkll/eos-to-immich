# Changelog

## 0.2.0 (2026-12-20)

- Optional page password: the status page and settings can only be opened after logging in.
- Tests run on GitHub for every push, on Python 3.10 and 3.13; images are only published when they pass.
- Prerelease tags no longer move `latest`.

## 0.1.0 (2026-12-19)

First release, tested on an EOS 80D with Immich v3.4.2.

- Pairs with the camera as a smartphone over the home Wi-Fi network and copies new
  photos and videos when the camera is switched on, also while it stays on.
- Uploads originals to Immich with duplicate checks, optionally into an album per day.
- Setup and status page at http://eos-to-immich.local.
- Docker image for amd64, arm64 and armv7.
