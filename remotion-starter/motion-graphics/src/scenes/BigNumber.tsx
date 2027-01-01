import type { FC } from "react";
import { u, useEnter, useProgress } from "../motion";
import { useSpoken } from "../spoken";
import { theme } from "../theme";

export const BigNumber: FC<{ value: number; label: string; prefix?: string; suffix?: string; decimals?: number; spoken?: string }> = ({
  value,
  label,
  prefix = "",
  suffix = "",
  decimals = 0,
  spoken,
}) => {
  const enter = useEnter();
  const progress = useProgress();
  const at = useSpoken()(spoken ?? "");
  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "center", textAlign: "center", gap: u(theme.space.gap) }}>
      <div style={{ ...enter(at), fontSize: u(theme.size.number), fontWeight: theme.font.strong, lineHeight: 1, letterSpacing: "-0.05em", fontVariantNumeric: "tabular-nums", color: theme.color.accent }}>
        {prefix}
        {(value * progress(at)).toLocaleString("en-US", { minimumFractionDigits: decimals, maximumFractionDigits: decimals })}
        {suffix}
      </div>
      <div style={{ ...enter(at + theme.motion.staggerFrames), fontSize: u(theme.size.body), lineHeight: 1.3, textWrap: "balance" }}>{label}</div>
    </div>
  );
};
