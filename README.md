<img src="assets/icon.png" width="96" alt="The Gray Cut icon">

# The Gray Cut

**An AI-powered video editor for Mac. It runs on the Claude Code or Codex subscription you
already have.**

> 🤖 **No AI API key needed.** The Gray Cut uses the `claude` or `codex` tool already signed
> in on your Mac. AI work counts toward that plan's limits.

You read a script to the camera and flub some lines. The Gray Cut listens to every
take, matches it to the script, keeps the good reads and removes the retakes and
long pauses. You check the cut, fix what you want, and export it to Premiere.

I built it for my YouTube channel, [The Gray Cat](https://www.youtube.com/@thegraytcat),
and I edit my own videos with it. It fits my workflow first, so expect rough edges.

## What it does

- **Cuts from a script.** It also works without a script, or when you retell the
  script in your own words.
- **Leaves doubtful cuts to you.** They go to a review queue. See
  [what it never cuts on its own](docs/never-cut-policy.md).
- **Edits with AI.** Ask for a change in plain words. Every AI edit can be undone.
- **Places screencasts with AI.** It matches your screen recordings to what you say.
- **Gives you a timeline.** Trim, split, move and undo in the app.
- **Exports** Premiere XML, DaVinci Resolve XML, MP4, OpenTimelineIO, subtitles and text.

The [guide](docs/guide.md) explains each part in detail.

## What you need

- A Mac with Apple silicon and macOS 13 or newer
- [uv](https://docs.astral.sh/uv/), which installs Python and the packages
- `ffmpeg`
- Xcode command line tools
- [Claude Code](https://code.claude.com/docs) or [Codex](https://developers.openai.com/codex),
  installed and signed in

You pick Claude or Codex in Settings. The basic cut from a script and local transcription
work without either.

## Run it

```bash
make run      # build and open the app
make install  # build the app and copy it into /Applications
```

`make install` replaces an older copy of The Gray Cut. The first local transcription
downloads a speech model of about 1.6 GB.

You can also make a cut from the command line:

```bash
uv run graycut align --script script.md --inputs 1.mp4 2.mp4 3.mp4 \
  --out exports/premiere.xml --otio exports/timeline.otio --diagnostics diagnostics/
```

## Where your footage goes

Local transcription is the default, and the audio stays on your Mac. Two choices send
data out:

- **ElevenLabs transcription** uploads the audio.
- **AI features** send transcript text, the reference files you pick and some video frames
  to Claude or Codex. **Map footage** sends one frame every two seconds of each
  screencast that is switched on.

The ElevenLabs key is stored in the macOS Keychain.

## What is not included

My own motion graphics are not in this repo. You get a small starter instead: press
**Set Up Motion Graphics** in the media bin. It has four simple scenes that you can change.
See [motion graphics](docs/motion-graphics.md).

The starter uses [Remotion](https://www.remotion.dev). Remotion is free for individuals,
non-profits and companies of up to three people. Bigger companies need a
[paid license](https://www.remotion.dev/docs/license). The rest of the app works without it.

## Tests

```bash
./scripts/regression.sh        # what your branch changed against origin/main
./scripts/regression.sh --all  # everything
```

Some tests compare the cut with real videos, and that footage is not in this repo. Most
of them skip themselves. `tests/test_golden.py` and `tests/test_scriptless_e2e.py` fail
without the footage, so expect those two failures.

## License

[MIT](LICENSE)
