import type { FC } from "react";
import { u, useEnter, useProgress } from "../motion";
import { theme } from "../theme";

export const TitleCard: FC<{ title: string; kicker?: string; subtitle?: string }> = ({ title, kicker, subtitle }) => {
  const enter = useEnter();
  const progress = useProgress();
  const { staggerFrames } = theme.motion;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: u(theme.space.gap) }}>
      {kicker && (
        <div style={{ ...enter(), fontSize: u(theme.size.label), fontWeight: theme.font.strong, letterSpacing: "0.14em", textTransform: "uppercase", color: theme.color.accent }}>
          {kicker}
        </div>
      )}
      <div style={{ ...enter(staggerFrames), fontSize: u(theme.size.title), fontWeight: theme.font.strong, lineHeight: 1.06, letterSpacing: "-0.03em", textWrap: "balance" }}>
        {title}
      </div>
      <div style={{ width: u(420 * progress(staggerFrames * 2)), height: u(20), borderRadius: u(10), background: theme.color.accent }} />
      {subtitle && (
        <div style={{ ...enter(staggerFrames * 3), fontSize: u(theme.size.body), lineHeight: 1.3, color: theme.color.muted, textWrap: "balance" }}>{subtitle}</div>
      )}
    </div>
  );
};
