import type { FC } from "react";
import { u, useEnter } from "../motion";
import { useSpoken } from "../spoken";
import { theme } from "../theme";

export type Bullet = { text: string; spoken?: string };

export const BulletList: FC<{ title: string; items: Bullet[] }> = ({ title, items }) => {
  const enter = useEnter();
  const spoken = useSpoken();
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: u(theme.space.gap) }}>
      <div style={{ ...enter(), fontSize: u(theme.size.heading), fontWeight: theme.font.strong, lineHeight: 1.1, letterSpacing: "-0.02em", marginBottom: u(40) }}>{title}</div>
      {items.map((item, i) => (
        <div
          key={item.text}
          style={{ ...enter(item.spoken ? spoken(item.spoken) : (i + 1) * theme.motion.staggerFrames), display: "flex", alignItems: "center", gap: u(72), fontSize: u(theme.size.body), lineHeight: 1.25 }}
        >
          <div
            style={{
              flex: "none",
              width: u(168),
              height: u(168),
              borderRadius: u(theme.space.radius),
              border: `${u(5)} solid ${theme.color.accent}`,
              display: "grid",
              placeItems: "center",
              boxSizing: "border-box",
              fontSize: u(theme.size.label),
              fontWeight: theme.font.strong,
              color: theme.color.accent,
            }}
          >
            {i + 1}
          </div>
          {item.text}
        </div>
      ))}
    </div>
  );
};
