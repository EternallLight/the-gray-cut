import type { CSSProperties, FC, ReactNode } from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { useProgress } from "../motion";
import { theme } from "../theme";

export const OverlayPlate: FC<{ children: ReactNode; side?: "left" | "right" }> = ({ children, side = "right" }) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const leaving = interpolate(frame, [durationInFrames - theme.motion.enterFrames, durationInFrames - 1], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const shown = Math.min(useProgress()(), leaving);
  const hidden = (1 - shown) * theme.overlay.slide * (side === "right" ? 1 : -1);
  return (
    <AbsoluteFill style={{ justifyContent: "center", alignItems: side === "right" ? "flex-end" : "flex-start", padding: theme.overlay.margin }}>
      <div
        style={{
          "--u": `${theme.overlay.scale}px`,
          boxSizing: "border-box",
          width: theme.overlay.width,
          padding: theme.overlay.padding,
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
