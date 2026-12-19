# Contributing

Camera reports are the most useful contribution right now. Use the
[camera report form](https://github.com/thrkll/eos-to-immich/issues/new?template=camera-report.yml),
whether it worked or not.

## Code

Plain Python 3.10+, standard library only. Please keep it that way unless there is a
good reason.

```sh
python3 -m unittest discover -s tests -v
```

The tests run against a simulated camera (`tests/fake_camera.py`) and a simulated
Immich server (`tests/fake_immich.py`), so no hardware is needed. They take a few
minutes.

A few rules the code follows, and changes should too:

- Only read from the camera. Never delete, rename or change anything on the card.
- Don't keep the camera awake or wake it up.
- Never return or log the Immich API key.
- Keep a downloaded file until Immich has confirmed it.

If you change how the camera connection works, say in the pull request which camera
you tested it on, or that you couldn't.
