import { loadFont } from "@remotion/google-fonts/Bitter";

const { fontFamily } = loadFont("normal", {
  weights: ["500", "800"],
  subsets: ["latin", "latin-ext", "cyrillic"],
});

export const look = {
  color: {
    backdrop: "#f6efe0",
    panel: "#fffaf0f5",
    line: "#1d1a1633",
    text: "#1d1a16",
    muted: "#5f564a",
    accent: "#c2321a",
  },
  font: { family: fontFamily, regular: 500, strong: 800 },
  background: (drift: number) => `repeating-linear-gradient(transparent 0 138px, #1d1a1614 138px 144px) 0 ${drift}px`,
  motion: { enterFrames: 44, staggerFrames: 20, rise: 0, slide: -220, damping: 200, drift: 144 },
};
