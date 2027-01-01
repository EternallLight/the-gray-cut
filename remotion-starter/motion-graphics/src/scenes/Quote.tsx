import type { FC } from "react";
import { u, useEnter } from "../motion";
import { theme } from "../theme";

export const Quote: FC<{ text: string; author?: string }> = ({ text, author }) => {
  const enter = useEnter();
  const { staggerFrames } = theme.motion;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: u(theme.space.gap), borderLeft: `${u(20)} solid ${theme.color.accent}`, paddingLeft: u(140) }}>
      <div style={{ ...enter(), fontSize: u(theme.size.heading), fontWeight: theme.font.strong, lineHeight: 1.18, letterSpacing: "-0.02em", textWrap: "balance" }}>“{text}”</div>
      {author && <div style={{ ...enter(staggerFrames * 2), fontSize: u(theme.size.body), color: theme.color.muted }}>{author}</div>}
    </div>
  );
};
