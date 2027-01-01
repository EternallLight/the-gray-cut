import { loadFont } from "@remotion/google-fonts/Manrope";

const { fontFamily } = loadFont("normal", {
  weights: ["500", "800"],
  subsets: ["latin", "latin-ext", "cyrillic"],
});

export const look = {
  color: {
    backdrop: "#0d1017",
    panel: "#121722f0",
    line: "#ffffff24",
    text: "#f5f7fb",
    muted: "#a3adbf",
    accent: "#ffb224",
  },
  font: { family: fontFamily, regular: 500, strong: 800 },
  background: (drift: number) => `radial-gradient(circle at ${18 + drift}% 12%, #26335c 0%, transparent 58%)`,
  motion: { enterFrames: 30, staggerFrames: 16, rise: 90, slide: 0, damping: 200, drift: 14 },
};
