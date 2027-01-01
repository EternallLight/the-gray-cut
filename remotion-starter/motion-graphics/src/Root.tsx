import type { FC } from "react";
import { AbsoluteFill, Composition, Folder, Sequence } from "remotion";
import { BigNumber, BulletList, OverlayPlate, Quote, Stage, TitleCard } from "./scenes";
import { SceneStart } from "./spoken";
import { SCENES_BY_SECTION } from "./videos/current-video/CurrentVideo";
import { FPS, HEIGHT, placeScenes, TIMING, WIDTH } from "./videos/current-video/timing";

const SCREEN = { fps: FPS, width: WIDTH, height: HEIGHT };
const PLACED = placeScenes(TIMING);

const Video: FC = () => (
  <AbsoluteFill>
    {PLACED.map(({ section, id, from, end }) => {
      const Scene = SCENES_BY_SECTION[section]?.[id];
      return Scene ? (
        <Sequence key={`${section}-${id}`} name={id} from={from} durationInFrames={end - from}>
          <SceneStart.Provider value={from}>
            <Scene />
          </SceneStart.Provider>
        </Sequence>
      ) : null;
    })}
  </AbsoluteFill>
);

const EXAMPLES: Record<string, FC> = {
  TitleCard: () => (
    <Stage>
      <TitleCard kicker="Chapter one" title="Start with a clear idea" subtitle="One scene, one thought." />
    </Stage>
  ),
  BulletList: () => (
    <Stage>
      <BulletList title="Before you record" items={[{ text: "Write the script" }, { text: "Check the sound" }, { text: "Clean the lens" }]} />
    </Stage>
  ),
  BigNumber: () => (
    <Stage>
      <BigNumber value={72} suffix="%" label="of viewers watch with the sound off" />
    </Stage>
  ),
  Quote: () => (
    <Stage>
      <Quote text="Make it simple, then make it move." author="A note to self" />
    </Stage>
  ),
  Overlay: () => (
    <OverlayPlate>
      <BigNumber value={3} suffix="×" label="faster than last year" />
    </OverlayPlate>
  ),
};

export const Root: FC = () => (
  <>
    <Composition id="Video" component={Video} {...SCREEN} durationInFrames={Math.max(1, ...PLACED.map(({ end }) => end))} />
    <Folder name="Examples">
      {Object.entries(EXAMPLES).map(([id, component]) => (
        <Composition key={id} id={id} component={component} {...SCREEN} durationInFrames={4 * FPS} />
      ))}
    </Folder>
  </>
);
