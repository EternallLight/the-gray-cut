---
name: video-builder
description: Builds the motion graphics scenes of this video from the brief that The Gray Cut wrote. Use for "/video-builder <slug>", "build the graphics", or "build the missing scenes".
---

# Build the scenes of a video

The Gray Cut wrote `videos/<slug>/motion-graphics-brief.json`. Build one scene file for every scene in it, and nothing else. Run all commands in `motion-graphics/`.

1. Run `npm run scene:list`. Each line names the scenes that need work:
   - `build:` has no file yet.
   - `build again:` the sentence, the idea or the mode changed. Change the file to match.
   - `check, no record:` has a file that was never recorded. Check it against the brief.
   - `delete:` is no longer in the plan. Delete the file, then run step 4, with no ids if nothing else changed.
   - `not found in the cut, the owner decides:` leave the file alone and report it.
2. Read the brief. For each scene:
   - `id` and `section` give the file: `src/videos/current-video/compositions/<section>/<id>.tsx`.
   - `idea` says what to show. `sentence` and `voiceover` say what the viewer hears.
   - `mode` picks the plate: `full` fills the screen, `overlay` sits beside the speaker.
   - `at` holds the first and the last word of the scene as positions in `words`. Each word is `[start, end, text]` in seconds.
3. Write the scene. Use one plate and one template from `src/scenes/`:

   ```tsx
   import type { FC } from "react";
   import { BulletList, Stage } from "../../../../scenes";

   export const SceneThreeChecks: FC = () => (
     <Stage>
       <BulletList title="Three checks" items={[{ text: "Sound", spoken: "the sound" }, { text: "Light", spoken: "the light" }]} />
     </Stage>
   );
   ```

   - `mode: full` takes `<Stage>`. `mode: overlay` takes `<OverlayPlate>`, with `side="left"` when the brief says the speaker is on the right.
   - The exported name equals the scene `id`.
   - `spoken` takes words from `voiceover`, spelled the same way. The item appears when they are said.
   - Show few words. Use only facts and numbers from the brief.
   - The owner picked a look for this video. `src/look.ts` names its file, and `src/theme.ts` hands it out. Look at it before you write the first scene.
   - Take every color, font, size and motion value from `theme`, in scenes and in templates. Never write a fixed color or font: the same scene must also work in the other looks, dark and light.
   - Never change `src/look.ts`, `src/looks/` or `src/theme.ts`.
   - Never import one scene from another. Share code through `src/scenes/`.
   - If no template fits, add a new one in `src/scenes/` and export it from `src/scenes/index.ts`.
4. Run `npm run scene:built -- <id> <id> …` with every scene that you built or checked. It registers the files and records the brief they were built for. Never edit `CurrentVideo.tsx` or a section's `index.tsx` by hand.
5. Run `npm run scene:timing`, `npm run check:scene-fit` and `npm run check:backgrounds`. Fix what they report.
   Then run `npm run check:look`. It lists lines that may hold a fixed color or font. Take each one from `theme`. Leave only what is not a color or font of the picture: words on the screen, an SVG id or a mask.
6. Use the `verify-scenes` skill.
7. Report the scenes that you built, and everything that needs the owner.
