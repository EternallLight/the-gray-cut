import sceneTiming from "./compositions/_shared/scene-timing.json";
import words from "./compositions/_shared/words.json";

export const VIDEO_SLUG = "";

export const FPS = 60;
export const WIDTH = 3840;
export const HEIGHT = 2160;

export type Row = { id: string; in: string; out: string };
export type Timing = Record<string, Row[]>;
export type Word = [start: number, end: number, text: string];

export const TIMING = sceneTiming as Timing;
export const WORDS = words as unknown as Word[];

export const toFrame = (time: string) => {
  const [minutes, seconds] = time.split(":").map(Number);
  return Math.round((minutes * 60 + seconds) * FPS);
};

export const placeScenes = (timing: Timing) =>
  Object.entries(timing)
    .flatMap(([section, rows]) => rows.map((row) => ({ section, id: row.id, from: toFrame(row.in), end: toFrame(row.out) })))
    .sort((a, b) => a.from - b.from);
