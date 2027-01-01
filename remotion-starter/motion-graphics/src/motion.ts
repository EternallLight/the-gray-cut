import type { CSSProperties } from "react";
import { spring, useCurrentFrame, useVideoConfig } from "remotion";
import { theme } from "./theme";

export const u = (size: number) => `calc(var(--u) * ${size})`;

export const useProgress = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  return (delay = 0) =>
    spring({ frame: frame - delay, fps, config: { damping: 200 }, durationInFrames: theme.motion.enterFrames });
};

export const useEnter = () => {
  const progress = useProgress();
  return (delay = 0): CSSProperties => {
    const shown = progress(delay);
    return { opacity: shown, transform: `translateY(${u((1 - shown) * theme.motion.rise)})` };
  };
};
