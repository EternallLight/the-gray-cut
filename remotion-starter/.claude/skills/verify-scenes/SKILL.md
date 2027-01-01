---
name: verify-scenes
description: Draws every built scene as pictures and checks them by eye. Use after building or changing a scene, or for "verify the scenes".
---

# Check the scenes by eye

No Studio, browser window or port is needed. Ignore `port`, `no-browser` and `pid-file` if they are given.

1. In `motion-graphics/`, run `npm run stills`. To check only some scenes, run `npm run stills -- <id> <id>`. To write somewhere else, add `--out <folder>`. It prints two pictures for each scene: one at 40% and one at 85% of its time.
2. Open every picture and look at it. Check that:
   - no text is cut off, overlaps or leaves the screen;
   - everything that the scene should show is there at 85%;
   - the words and numbers match the brief;
   - an overlay stays on its own side and the rest of the picture is empty.
3. Fix what is wrong and draw that scene again.
4. Verification passed only if you looked at every picture and nothing is left to fix. List what is left.
