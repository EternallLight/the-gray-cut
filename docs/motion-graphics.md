# Motion graphics

The Gray Cut plans the motion graphics and puts them on the timeline. A
[Remotion](https://www.remotion.dev) project draws them. This page shows how to get that
project, how to change it, and what the app expects from it.

## Remotion license

Remotion has its own license, separate from The Gray Cut. These are the terms on
January 1, 2027:

- **Free** for individuals, non-profits and companies of up to three people. Everyone in
  the company counts, not only the people who use Remotion. Commercial videos are fine.
- **Free to try** for everybody else.
- **Paid** for bigger companies.

Read the current terms before you use it at work:
[license](https://www.remotion.dev/docs/license) and
[prices](https://www.remotion.dev/docs/license/pricing).

## Set up the starter

You need Node.js 22 or newer. Get it from [nodejs.org](https://nodejs.org), or run
`brew install node` in Terminal. **Generate Motion Graphics** also needs Claude Code,
installed and signed in.

1. Open your project in The Gray Cut.
2. In the media bin, under **Motion graphics**, press **Set Up Motion Graphics**.

The app creates a folder named `<your project> Graphics` next to your project, installs
its packages, downloads the browser that draws the scenes, and links the folder. It takes
a few minutes and about 800 MB. Each video gets its own folder. Remotion cannot open names
with `!`, `?` or `:`, so these become `_`.

If a step fails, the card says why, and you can press the button again. The app never
changes a folder that already exists. If one is in the way, rename it or move it.

## Make the graphics

1. Press **Plan Coverage**. The plan picks the sentences that get a graphic.
2. Pick a **Look** on the **Motion graphics** card. See [Looks](#looks).
3. Build the scenes, in one of two ways:
   - **With AI:** press **Generate Motion Graphics**. It writes the scenes and places
     drafts on the timeline.
   - **By hand:** see [Add a scene](#add-a-scene). Then choose **File > Align and Render
     Graphics** once. It renders the scenes in full size and places them.
4. When the scenes are on the timeline, the card shows **Render All**. It renders the
   changed scenes in full size and places them.

## Looks

A look is a set of colors, fonts, background and motion. The starter has three. The same scenes
work in all of them:

![The same two scenes in the looks Night, Paper and Pop](images/looks.png)

| Look | Style |
| --- | --- |
| Night | dark blue with yellow; parts rise softly |
| Paper | light paper with a book font; parts slide in slowly |
| Pop | bright purple with a heavy font; parts jump in |

Pick one under **Look** on the **Motion graphics** card. Each video has its own graphics folder,
so each video has its own look. Finished graphics keep their look until you render them again.

## Change the starter

Open a terminal in the `motion-graphics` folder of your graphics folder. `npm run studio`
opens Remotion Studio in your browser. Its **Examples** folder shows every template.

### Add your own look

A look is one file in `src/looks/`.

1. Copy a look that is close to what you want, for example `src/looks/paper.ts` to
   `src/looks/my-look.ts`. The app shows it as **My Look**.
2. Change the values:

   | Value | What it does |
   | --- | --- |
   | `color` | `backdrop` is the base color and `panel` is the card of an overlay. `line` is its border. `text`, `muted` and `accent` are for the words. |
   | `font` | the font and its normal and strong weight |
   | `background` | a CSS gradient that lies on `backdrop`; for a plain color, put `"none"` in place of the gradient |
   | `motion` | `enterFrames` is how long a part takes to appear, 2 or more. `staggerFrames` is the wait before the next one. `rise` and `slide` are how far it comes from below and from the right; a negative number turns the direction. Less `damping` bounces more, and `200` does not bounce. `drift` is how much the background moves. |

3. Go back to The Gray Cut and pick it under **Look**.

`src/look.ts` names the picked look. If you work without the app, change the name there. Sizes
and spaces are the same in every look. They are in `src/theme.ts`.

Keep the text easy to read on a phone: dark on light or light on dark.

### Change the font

To change the font, pick one from
[the Google Fonts list](https://www.remotion.dev/docs/google-fonts/get-available-fonts)
and change the import at the top of your look. For example, for Inter:

```ts
import { loadFont } from "@remotion/google-fonts/Inter";
```

Then run `npm run check:scene-fit`. Not every font has the weights 500 and 800, or every
alphabet. If the check complains about `weights`, pick two weights that the font has and change
them in `weights` and in `font`. If it complains about `subsets`, remove the alphabet that the
font does not have, for example `"cyrillic"`.

After a change of look, or any change in `src/looks/` or `src/theme.ts`, every finished scene
shows **Changed**. **Render All** renders them again.

### Add a scene

The brief decides which scenes exist, so first make sure that the sentence is planned as a
graphic. Then:

1. Run `npm run scene:list`. It prints the scenes that have no file yet, for example
   `build: Intro/SceneCheckTheSound`. If it says that there is no brief, press **Write brief
   only** in the **Motion graphics** menu of the media bin.
2. Create `src/videos/current-video/compositions/Intro/SceneCheckTheSound.tsx`. The file,
   the folder and the exported name must match the line from step 1:

   ```tsx
   import type { FC } from "react";
   import { BulletList, Stage } from "../../../../scenes";

   export const SceneCheckTheSound: FC = () => (
     <Stage>
       <BulletList
         title="Before you record"
         items={[
           { text: "The script", spoken: "the script" },
           { text: "The sound", spoken: "the sound" },
         ]}
       />
     </Stage>
   );
   ```

3. Run `npm run scene:built -- SceneCheckTheSound`. It registers the file and remembers the
   sentence it was built for. If that sentence changes later, `scene:list` says
   `build again`.
4. To look at it, run `npm run scene:timing` and then `npm run stills -- SceneCheckTheSound`.
   The second command prints the paths of two pictures.
5. When `scene:list` has nothing left to do, choose **File > Align and Render Graphics** in
   the app. It needs every planned scene.

If a scene leaves the plan, `scene:list` prints `delete:` with its name. Delete the file and
run `npm run scene:built` without a name.

Take every color and font from `theme`, so that the scene fits every look. `npm run check:look`
lists lines that may hold a fixed one.

Every scene is one **plate** with one **template** inside:

| Plate | Use it for |
| --- | --- |
| `<Stage>` | `full` scenes. It fills the screen. |
| `<OverlayPlate side="left">` | `overlay` scenes beside the speaker. `side` is `right` if you leave it out. |

| Template | Props |
| --- | --- |
| `<TitleCard>` | `title`, `kicker`, `subtitle` |
| `<BulletList>` | `title`, `items` with `text` and `spoken` |
| `<BigNumber>` | `value`, `label`, `prefix`, `suffix`, `decimals`, `spoken` |
| `<Quote>` | `text`, `author` |

`spoken` takes words from the voiceover. The part appears when they are said. The brief
lists the `mode` and the `voiceover` of every scene.

### Add a template

1. Create a component in `src/scenes/`, for example `src/scenes/Badge.tsx`:

   ```tsx
   import type { FC } from "react";
   import { u, useEnter } from "../motion";
   import { theme } from "../theme";

   export const Badge: FC<{ text: string }> = ({ text }) => {
     const enter = useEnter();
     return <div style={{ ...enter(), fontSize: u(theme.size.title), color: theme.color.accent }}>{text}</div>;
   };
   ```

2. Export it in `src/scenes/index.ts`.
3. Use it in a scene, inside `<Stage>` or `<OverlayPlate>`.

Scenes share code only through `src/scenes/`. A scene that imports another scene is refused.

Write sizes as `u(number)`. `u` shrinks them in the small overlay. `enter(frames)` makes a
part appear after that many frames, in the motion of the look. There are 60 frames in a second.

### Add icons

Save an SVG or PNG in `public/icons/` and show it in a template or a scene:

```tsx
import { Img, staticFile } from "remotion";

<Img src={staticFile("icons/star.svg")} style={{ width: 400 }} />
```

### Add sounds

Save the sound in `public/sounds/` and put it inside the plate:

```tsx
import { Html5Audio, staticFile } from "remotion";

<Html5Audio src={staticFile("sounds/pop.mp3")} volume={0.4} />
```

The starter has no icons or sounds. Use only files that you have the right to use.

## Use your own Remotion project

Any Remotion project works if it keeps the contract below. To link it, choose its
`videos/<name>` folder with the folder button under **Video folder**. The setup button
never touches a linked project.

### Folder layout

```text
<root>/
  .claude/skills/video-builder/SKILL.md   builds the scenes (Generate)
  .claude/skills/verify-scenes/SKILL.md   checks the pictures (Generate)
  videos/<name>/                          the linked video folder
    motion-graphics-brief.json            written by the app
  motion-graphics/
    package.json                          with check:scene-fit and check:backgrounds
    node_modules/                         with tsx
    out/<name>-timeline/                  the rendered files
    scripts/
      scene-timing.py
      scene-record.py
      render-timeline.ts
      list-state.ts
      frozen-copy.ts
    src/videos/current-video/
      timing.ts                           holds VIDEO_SLUG = "<name>"
      CurrentVideo.tsx                    SCENES_BY_SECTION: section → its SCENES
      compositions/
        <Section>/Scene<Name>.tsx         one file for each scene
        <Section>/index.tsx               SCENES: every scene of the section
        _shared/scene-timing.json         written by scene-timing.py
        _shared/words.json                written by scene-timing.py
```

The app keeps its own records next to `<root>`, in `.graycut-jobs` and
`.graycut-workspaces`.

Scene ids are `<Section>__<Scene>` in file names and in the app. The app reads
`CurrentVideo.tsx` and each `index.tsx` as text, so keep them in this form:

```tsx
import { SCENES as ScenesIntro } from "./compositions/Intro";

export const SCENES_BY_SECTION = {
  Intro: ScenesIntro,
};
```

```tsx
import { SceneCheckTheSound } from "./SceneCheckTheSound";

export const SCENES = {
  SceneCheckTheSound,
};
```

The app also looks for the flag names in the text of your scripts, to see what they can do.
Write each flag somewhere in full, for example in a usage line: `--plan`, `--out-root` and
`--print` in `scene-timing.py`, and `--out`, `--frozen` and `--draft` in `render-timeline.ts`.

A scene counts as an overlay when its file uses `<OverlayPlate`, `<ChromaOverlay`,
`<ChipStack` or `OVERLAY_BACKGROUND`.

### The brief

`motion-graphics-brief.json` holds the plan:

| Field | Meaning |
| --- | --- |
| `version` | `1` |
| `plan` | `used`, `stale` or `none` |
| `timing` | `recorded` from the cut, or `estimated` before the cut exists |
| `words` | every spoken word as `[start, end, text]`, in seconds |
| `scenes` | the scenes in spoken order |
| `not_found` | ids of planned scenes whose sentence is not in the cut |
| `split` | ids of scenes whose sentence is in the cut in pieces |

Each scene has `id`, `section`, `section_title`, `span`, `mode` (`full` or `overlay`),
`idea`, `sentence`, `voiceover` and `at`. `at` holds the positions of its first and last
word in `words`. `under` and `refs` are there when the plan has them.

### Timing script

```bash
python3 scripts/scene-timing.py <name> --srt <words.srt> --plan <brief.json> --complete --out-root <folder>
python3 scripts/scene-timing.py <name> --plan <brief.json> --print
```

| Flag | Meaning |
| --- | --- |
| `--plan` | the brief to read |
| `--srt` | the words as subtitles; the starter does not need them |
| `--complete` | stop unless every planned scene is built and nothing extra is there |
| `--out-root` | the `motion-graphics` folder to write into |
| `--print` | print JSON and write nothing |

It writes `scene-timing.json` and `words.json`. With `--print`, the app reads the key
`timing` from the output. Both have the same form:

```json
{ "Intro": [{ "id": "SceneCheckTheSound", "in": "0:16.100", "out": "0:24.380" }] }
```

To stop, it exits with a code other than 0. The app shows the last line of its errors.

### Render script

```bash
tsx scripts/render-timeline.ts --frozen --out <new folder> [flags]
```

| Flag | Meaning |
| --- | --- |
| `--out` | the new folder to fill |
| `--frozen` | the script runs inside a frozen copy of the project |
| `--reuse <folder>` | copy scenes that did not change from this folder |
| `--draft` | render at a quarter of the size |
| `--only <id>` | render this scene and reuse every other file |
| `--placed <id,id>` | with `--only`, the scenes on the timeline; they must not be lost |
| `--scale <0-1>` | render smaller; only for tests |

It renders at 60 frames per second. The output folder covers the video from its start to
the end of the last scene, without holes:

- `001__Intro__SceneCheckTheSound.mp4` is a `full` scene.
- `003__Intro__SceneTwo.mov` is an `overlay` scene, ProRes 4444 with a transparent background.
- `002__gap.mov` is an empty, transparent piece between scenes. The app adds up the lengths
  of all files to find the place of each scene, so the gaps must be there.
- `.timeline-manifest.json` lists the files: `{ "segments": [{ "file": "…", "size": 123 }] }`.
  More keys are allowed.

The app reads these two lines of the output for the progress:

```text
4 to render, 0 reused, 7 segments
✓ [3/7] frames 966-1461 → 003__Intro__SceneTwo.mov
```

To refuse a render, print a line that starts with `✗ ` and exit with code 2. The app shows
that line.

### The other scripts

Before a render, the app makes the frozen copy, runs the timing script, and runs
`npm run check:scene-fit` and `npm run check:backgrounds` in the copy. An exit code other
than 0 stops the render. In the starter, the first one checks the types, and the second one
checks that every scene has one plate and imports no other scene.

`frozen-copy.ts <motion-graphics folder> <new folder>` copies the project without `out` and
links `node_modules`, so you can edit scenes while the app renders.

`list-state.ts --slug <name> --plan <brief.json> --cache <folder> --drafts` prints the list
for the media bin as one JSON object:

- `slug` and `active`: the asked video and the one in `timing.ts`.
- `problems`: objects with `kind`, `message` and `blocking`.
- `scenes`: objects with `id`, `section`, `name`, `start` and `end` in frames (`end` is the
  last frame), `source` (`present` or `missing`), `media` (`none`, `fresh`, `stale` or
  `draft`), `blocked` (a reason or `null`), `file`, `overlay`, `hint`, `usesWebGL` and
  `preview`.

`scene-record.py <name>` prints the work list for **Generate Motion Graphics**. Each line
starts with `build:`, `build again:`, `check, no record:`, `delete:` or
`not found in the cut, the owner decides:`, or the only line starts with `nothing to do:`.

**Generate Motion Graphics** starts Claude Code in `<root>` with `/video-builder <name>`.
The builder ends with the line `BUILD RESULT: verified`, `BUILD RESULT: findings` or
`BUILD RESULT: stopped`. The app gives it the rules for this line.

When the app runs a Node script, `GRAYCUT_PYTHON` holds the path of its own Python.

The **Look** menu is optional. It lists the files in `motion-graphics/src/looks/` and appears
when `motion-graphics/src/look.ts` has the line `export { look } from "./looks/night";` with
one of their names. A new pick changes only that line.

Live preview needs one more folder, `<root>/graphics-preview`. The starter does not have it,
so the viewer shows the last render of a changed scene.
