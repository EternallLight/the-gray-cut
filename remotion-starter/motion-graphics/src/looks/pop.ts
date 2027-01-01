import { loadFont } from "@remotion/google-fonts/Rubik";

const { fontFamily } = loadFont("normal", {
  weights: ["500", "900"],
  subsets: ["latin", "latin-ext", "cyrillic"],
});

export const look = {
  color: {
    backdrop: "#5a17d6",
    panel: "#5a17d6f5",
    line: "#ffffff4d",
    text: "#ffffff",
    muted: "#e3d3ff",
    accent: "#d8ff3e",
  },
  font: { family: fontFamily, regular: 500, strong: 900 },
  background: (drift: number) => `radial-gradient(circle at 100% 100%, #ff3d9a 9%, #7a2cf0 9.1% ${34 + drift}%, transparent ${34.1 + drift}%)`,
  motion: { enterFrames: 40, staggerFrames: 10, rise: 320, slide: 0, damping: 11, drift: 8 },
};
