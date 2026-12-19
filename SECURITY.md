# Security

Please report security problems privately through
[GitHub's private vulnerability reporting](https://github.com/thrkll/eos-to-immich/security/advisories/new)
rather than in a public issue.

## What to expect from the design

- The setup page is meant for your home network only. Don't expose it, or the
  camera's port 15740, to the internet.
- By default the page has no password: anyone on your network can open it and change
  the settings, including the Immich server photos go to. Set a password under
  Settings → Page password to stop that. The status stays readable to everyone on the
  network.
- The page only accepts changes from itself (Host and Origin checks, JSON only), which
  protects against other web sites, including DNS rebinding.
- The Immich API key is stored in `data/immich-api-key` (mode 600) and is never sent to
  the page or written to the log. It is only sent to the Immich address it was saved
  for. It needs no permission to delete anything.
- The page password is stored as a salted PBKDF2 hash in `data/page-password`.
  Deleting that file removes the password.
