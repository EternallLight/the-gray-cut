import type { CSSProperties, FC, ReactNode } from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { theme } from "../theme";

export const Stage: FC<{ children: ReactNode }> = ({ children }) => {
  const { durationInFrames } = useVideoConfig();
  const drift = interpolate(useCurrentFrame(), [0, durationInFrames], [0, theme.motion.drift]);
  const { backdrop, glow, text } = theme.color;
  return (
    <AbsoluteFill
      style={{
        "--u": "1px",
        justifyContent: "center",
        padding: theme.space.page,
        color: text,
        fontFamily: theme.font.family,
        fontWeight: theme.font.regular,
        background: `radial-gradient(circle at ${18 + drift}% 12%, ${glow} 0%, transparent 58%), ${backdrop}`,
      } as CSSProperties}
    >
      {children}
    </AbsoluteFill>
  );
};
