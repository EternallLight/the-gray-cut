import { loadFont } from "@remotion/google-fonts/Manrope";

const { fontFamily } = loadFont("normal", {
  weights: ["500", "800"],
  subsets: ["latin", "latin-ext", "cyrillic"],
});

export const theme = {
  color: {
    backdrop: "#0d1017",
    glow: "#26335c",
    panel: "#121722f0",
    line: "#ffffff24",
    text: "#f5f7fb",
    muted: "#a3adbf",
    accent: "#ffb224",
  },
  font: { family: fontFamily, regular: 500, strong: 800 },
  size: { number: 720, title: 290, heading: 190, body: 128, label: 78 },
  space: { page: 300, gap: 80, radius: 44 },
  overlay: { width: 900, margin: 100, padding: 72, scale: 0.42 },
  motion: { enterFrames: 30, staggerFrames: 16, rise: 90, drift: 14 },
};
