// CommentaryThumb (CLP-148b): props validation (the same fixtures pydantic checks in
// tests/test_commentary_thumb.py) and the still's pure layout: the words stay inside the
// centre 1080x1350 of the frame and clear of the channel icon, at any length.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import {
  fitSize,
  ICON_BOX,
  lineSplits,
  SAFE_BOTTOM_PX,
  SAFE_TOP_PX,
  TEXT_BAND,
  TEXT_W,
  THUMB_LINE_HEIGHT,
  THUMB_MAX_LINES,
  textExtent,
  thumbText,
  widthOf,
} from "../src/commentary/thumbLayout";
import { parseThumbProps, ThumbValidationError } from "../src/commentary/thumbValidate";
import { HEIGHT, WIDTH } from "../src/types";

const FIXTURES = join(import.meta.dirname, "fixtures", "thumb");
const load = (kind: "valid" | "invalid") =>
  readdirSync(join(FIXTURES, kind))
    .filter((f) => f.endsWith(".json"))
    .sort()
    .map((f) => [f, JSON.parse(readFileSync(join(FIXTURES, kind, f), "utf8"))] as const);

describe("parseThumbProps", () => {
  it("has fixtures on both sides", () => {
    expect(load("valid").length).toBeGreaterThan(0);
    expect(load("invalid").length).toBeGreaterThan(0);
  });

  it("accepts the Python plan unchanged", () => {
    const raw = JSON.parse(readFileSync(join(FIXTURES, "valid", "plan.json"), "utf8"));
    expect(parseThumbProps(raw)).toEqual(raw);
  });

  it("fills in a missing icon as null", () => {
    const raw = JSON.parse(readFileSync(join(FIXTURES, "valid", "vertical_without_icon.json"), "utf8"));
    expect(parseThumbProps(raw).icon).toBeNull();
  });

  it.each(load("valid"))("accepts valid/%s", (_name, props) => {
    expect(() => parseThumbProps(props)).not.toThrow();
  });

  it.each(load("invalid"))("rejects invalid/%s", (_name, props) => {
    expect(() => parseThumbProps(props)).toThrow(ThumbValidationError);
  });

  it("names the error on one line for the Python side", () => {
    expect(() => parseThumbProps({})).toThrow(/^invalid thumbnail props: /);
    try {
      parseThumbProps({ schema_version: 1 });
    } catch (err) {
      expect(String(err)).toMatch(/^ThumbValidationError: invalid thumbnail props: /);
      expect(String(err)).not.toContain("\n");
    }
  });
});

const TEXTS = [
  "Wait, what",
  "NO MASK?!",
  "Five Cops Behind",
  "He walked",
  "Can Kai Cenat really",
  "Unbelievable",
  "WWWW WWWW WWWW WWWWWWWWW", // 24 of the widest letter
  "MMMMMMMMMMMMMMMMMMMMMMMM", // one 24-letter word
  "I am so cooked",
];

describe("thumbnail layout", () => {
  it("frames the centre 1080x1350 of the 1080x1920 still", () => {
    expect([SAFE_TOP_PX, SAFE_BOTTOM_PX]).toEqual([285, 1635]);
    expect(SAFE_BOTTOM_PX - SAFE_TOP_PX).toBe(1350);
    expect((HEIGHT - 1350) / 2).toBe(SAFE_TOP_PX);
  });

  it.each(TEXTS)("keeps %j inside the centre, within the width, on at most 4 lines", (text) => {
    const layout = thumbText(text);
    const [top, bottom] = textExtent(layout);
    expect(top).toBeGreaterThanOrEqual(SAFE_TOP_PX);
    expect(bottom).toBeLessThanOrEqual(SAFE_BOTTOM_PX);
    expect(top).toBeGreaterThanOrEqual(TEXT_BAND.top);
    expect(bottom).toBeLessThanOrEqual(TEXT_BAND.bottom);
    expect(layout.lines.length).toBeLessThanOrEqual(THUMB_MAX_LINES);
    for (const line of layout.lines) {
      expect(widthOf(line, layout.fontSize)).toBeLessThanOrEqual(TEXT_W);
    }
    expect(layout.lines.join(" ")).toBe(text.toUpperCase());
  });

  it("makes short words big: two short words get the largest size", () => {
    expect(thumbText("NO MASK").fontSize).toBeGreaterThanOrEqual(180);
    expect(thumbText("Five Cops Behind").fontSize).toBeGreaterThan(
      thumbText("WWWW WWWW WWWW WWWWWWWWW").fontSize,
    );
  });

  it("keeps the channel icon in a corner of the centre, clear of the words", () => {
    expect(ICON_BOX.top).toBeGreaterThanOrEqual(SAFE_TOP_PX);
    expect(ICON_BOX.left).toBeGreaterThanOrEqual(0);
    expect(ICON_BOX.left + ICON_BOX.size).toBeLessThan(WIDTH / 4); // a corner, not the middle
    expect(ICON_BOX.top + ICON_BOX.size).toBeLessThan(TEXT_BAND.top);
    for (const text of TEXTS) {
      const [top] = textExtent(thumbText(text));
      expect(top).toBeGreaterThan(ICON_BOX.top + ICON_BOX.size);
    }
  });

  it("tries the line breaks with fewer lines first, so a tie keeps fewer lines", () => {
    const counts = lineSplits(["A", "B", "C", "D"], THUMB_MAX_LINES).map((l) => l.length);
    expect(counts).toEqual([...counts].sort((a, b) => a - b));
    expect(counts).toHaveLength(8);
    expect(lineSplits(["A", "B", "C"], 2).map((l) => l.length)).toEqual([1, 2, 2]);
  });

  it("prefers fewer lines when they give the same size", () => {
    // Every 2-4 word text of these words: the chosen breaks have the fewest lines of all
    // breaks that reach the chosen size.
    const pool = ["NO", "MASK", "AT", "ALL", "WWW", "HEIST", "BIG", "I", "COPS", "WAIT"];
    let checked = 0;
    for (const a of pool)
      for (const b of pool)
        for (const c of ["", ...pool])
          for (const d of c ? ["", ...pool] : [""]) {
            const text = [a, b, c, d].filter(Boolean).join(" ");
            const layout = thumbText(text);
            const fewest = Math.min(
              ...lineSplits(text.split(" "), THUMB_MAX_LINES)
                .filter((lines) => fitSize(lines) === layout.fontSize)
                .map((lines) => lines.length),
            );
            expect(layout.lines.length, text).toBe(fewest);
            checked++;
          }
    expect(checked).toBeGreaterThan(1000);
  });

  it("sets the line box the extent is measured with", () => {
    const layout = thumbText("Five Cops Behind");
    const [top, bottom] = textExtent(layout);
    expect(bottom - top).toBeGreaterThanOrEqual(layout.lines.length * layout.fontSize * THUMB_LINE_HEIGHT);
  });
});
