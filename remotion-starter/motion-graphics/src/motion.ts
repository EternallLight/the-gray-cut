import type { CSSProperties } from "react";
import { spring, useCurrentFrame, useVideoConfig } from "remotion";
import { theme } from "./theme";

export const u = (size: number) => `calc(var(--u) * ${size})`;

export const useProgress = (damping = 200) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  return (delay = 0) =>
    spring({ frame: frame - delay, fps, config: { damping }, durationInFrames: theme.motion.enterFrames });
};

export const useEnter = () => {
  const { rise, slide, damping } = theme.motion;
  const progress = useProgress(damping);
  return (delay = 0): CSSProperties => {
    const shown = progress(delay);
    return { opacity: shown, transform: `translate(${u((1 - shown) * slide)}, ${u((1 - shown) * rise)})` };
  };
};
