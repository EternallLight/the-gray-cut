# Install The Gray Cut

## What you need

- A Mac with Apple silicon and macOS 14 or newer
- `ffmpeg`. If it is missing, the app opens **Setup Checklist** and shows a command that gets
  it, with or without [Homebrew](https://brew.sh).
- [Claude Code](https://code.claude.com/docs) or [Codex](https://developers.openai.com/codex),
  installed and signed in, for the AI features

## Install the download

1. Download [The-Gray-Cut.dmg](https://github.com/EternallLight/the-gray-cut/releases/latest/download/The-Gray-Cut.dmg).
2. Open the file and drag **The Gray Cut** into **Applications**.
3. Open the app from Applications. macOS blocks it. Click **Done**, not **Move to Trash**.
4. Open **System Settings > Privacy & Security** and scroll down to **Security**.
5. Next to the line about The Gray Cut, click **Open Anyway**.
6. Click **Open Anyway** again and confirm with your password or Touch ID.

After that, the app opens like any other. macOS can ask again when you install a newer
version.

macOS blocks the app because it has no paid Apple Developer signature, so Apple has not
checked it. Every release is built on GitHub from the code in this repo.

## Make a release

These steps are for the owner of the repo.

1. Set the new version. This command changes `pyproject.toml` and `uv.lock`:

   ```bash
   uv version 1.0.0
   ```

2. Commit the two files and merge them into `main`.
3. Tag that commit and push the tag. The tag is `v` and the same version:

   ```bash
   git switch main && git pull
   git tag v1.0.0
   git push origin v1.0.0
   ```

The [Release workflow](../.github/workflows/release.yml) builds the app, signs it, checks
it and publishes the release. It stops if the tag and the version differ.

The workflow signs with the certificate in two repository secrets,
`SIGNING_CERTIFICATE_P12` (base64) and `SIGNING_CERTIFICATE_PASSWORD`. Its name must be
`The Gray Cut`. Use the same certificate for every release. With a new one, macOS treats an
update as a different app and asks for its permissions again.
