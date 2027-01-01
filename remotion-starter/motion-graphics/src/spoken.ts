import { createContext, useContext } from "react";
import { useVideoConfig } from "remotion";
import { FPS, WORDS } from "./videos/current-video/timing";

export const SceneStart = createContext(0);

const split = (text: string): string[] => text.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? [];

export const useSpoken = () => {
  const start = useContext(SceneStart);
  const { durationInFrames } = useVideoConfig();
  return (phrase: string): number => {
    const wanted = split(phrase);
    const heard = WORDS.map(([at, , text]) => ({ frame: Math.round(at * FPS) - start, text }))
      .filter(({ frame }) => frame >= 0 && frame < durationInFrames)
      .flatMap(({ frame, text }) => split(text).map((word) => ({ frame, word })));
    const first = heard.findIndex((_, i) => wanted.every((word, j) => heard[i + j]?.word === word));
    return heard[first]?.frame ?? 0;
  };
};
