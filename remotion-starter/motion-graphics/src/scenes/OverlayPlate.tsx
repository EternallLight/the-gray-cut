import type { CSSProperties, FC, ReactNode } from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { useProgress } from "../motion";
import { theme } from "../theme";

const BAND = 900;
const MARGIN = 100;

export const OverlayPlate: FC<{ children: ReactNode; side?: "left" | "right" }> = ({ children, side = "right" }) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const leaving = interpolate(frame, [durationInFrames - theme.motion.enterFrames, durationInFrames - 1], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const shown = Math.min(useProgress()(), leaving);
  const hidden = (1 - shown) * theme.motion.rise * (side === "right" ? 1 : -1);
  return (
    <AbsoluteFill style={{ justifyContent: "center", alignItems: side === "right" ? "flex-end" : "flex-start", padding: MARGIN }}>
      <div
        style={{
          "--u": "0.42px",
          boxSizing: "border-box",
          width: BAND,
          padding: 72,
          borderRadius: theme.space.radius,
          border: `3px solid ${theme.color.line}`,
          background: theme.color.panel,
          color: theme.color.text,
          fontFamily: theme.font.family,
          fontWeight: theme.font.regular,
          opacity: shown,
          transform: `translateX(${hidden}px)`,
        } as CSSProperties}
      >
        {children}
      </div>
    </AbsoluteFill>
  );
};
