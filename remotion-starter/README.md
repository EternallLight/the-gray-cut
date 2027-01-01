# Motion graphics for The Gray Cut

This folder holds the Remotion project of one video. The Gray Cut made it and renders from it.

- `videos/<name>/` holds the script and the brief: the list of scenes to build.
- `motion-graphics/src/videos/current-video/compositions/` holds the scenes.
- `motion-graphics/src/looks/` holds the looks: colors, fonts, background and motion. `src/look.ts` names the picked one.
- `motion-graphics/src/theme.ts` holds the sizes and spaces, and gives the picked look to the scenes.
- `motion-graphics/src/scenes/` holds the templates: title card, bullet list, big number and quote.

See every template: run `npm run studio` in `motion-graphics/`.

The full guide is [docs/motion-graphics.md](https://github.com/EternallLight/the-gray-cut/blob/main/docs/motion-graphics.md).

## License

The code in this folder is part of The Gray Cut. Remotion has its own license. It is free for
individuals, non-profits and companies of up to three people. Bigger companies need a paid
license: [remotion.dev/docs/license](https://www.remotion.dev/docs/license).
