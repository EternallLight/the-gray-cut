# The Gray Cut

<p align="center">
  <img src="assets/hero.png" alt="Three chunky gray British Shorthair cats at a desk: one edits a video in The Gray Cut on a big monitor, one holds a strip of film, one naps under the lamp" width="100%">
</p>

**The free, open-source AI video editor for Mac. No new subscription: it runs on the Claude
or Codex plan you already have.**

> 🤖 **No AI API key needed.** The Gray Cut uses the `claude` or `codex` tool already signed
> in on your Mac. AI work counts toward that plan's limits.

You read a script to the camera and flub some lines. The Gray Cut listens to every
take, matches it to the script, keeps the good reads and removes the retakes and
long pauses. You check the cut, fix what you want, and export it to Premiere.

![The Gray Cut with a finished rough cut: the media list, the video preview, a timeline with screencast, talking-head and narration tracks, and the transcript](assets/screenshots/timeline.webp)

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
- **Starts with an empty timeline too.** Pick **Blank** in the New Project window.
- **Exports** Premiere XML, DaVinci Resolve XML, MP4, OpenTimelineIO, subtitles and text.

The review queue lists what the app is not sure about, with the reason, so you can check it:

![The review queue with one script line that has no good take and three trimmed restarts to confirm](assets/screenshots/review.webp)

In the chat you ask for an edit in plain words. Here it put two screen recordings where the
speaker talks about them:

![The chat beside the timeline: one request, the steps the AI took, two added clips and an Undo button](assets/screenshots/chat.webp)

The footage in these pictures is made up. The [guide](docs/guide.md) explains screencasts, the
timeline, exports and more in detail.

## What you need

- A Mac with Apple silicon and macOS 14 or newer
- Footage in English: both transcription options, local and ElevenLabs, are set to English
- [uv](https://docs.astral.sh/uv/), which installs Python and the packages
- `ffmpeg`
- Xcode command line tools
- [Claude Code](https://code.claude.com/docs) or [Codex](https://developers.openai.com/codex),
  installed and signed in

You pick Claude or Codex in Settings. The basic cut from a script and local transcription
work without either.

## Download

[Download The Gray Cut](https://github.com/EternallLight/the-gray-cut/releases/latest/download/The-Gray-Cut.dmg)
and drag it into Applications. The download does not need `uv` or the Xcode tools. macOS
blocks the first open, so [allow it once in System Settings](docs/install.md).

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
