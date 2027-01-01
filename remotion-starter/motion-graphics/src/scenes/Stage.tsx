import type { CSSProperties, FC, ReactNode } from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { theme } from "../theme";

export const Stage: FC<{ children: ReactNode }> = ({ children }) => {
  const { durationInFrames } = useVideoConfig();
  const drift = interpolate(useCurrentFrame(), [0, durationInFrames], [0, theme.motion.drift]);
  return (
    <AbsoluteFill
      style={{
        "--u": "1px",
        justifyContent: "center",
        padding: theme.space.page,
        color: theme.color.text,
        fontFamily: theme.font.family,
        fontWeight: theme.font.regular,
        background: `${theme.background(drift)}, ${theme.color.backdrop}`,
      } as CSSProperties}
    >
      {children}
    </AbsoluteFill>
  );
};
