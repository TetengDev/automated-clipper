import type React from "react";
import { type CalculateMetadataFunction, Composition, Still } from "remotion";
import { Clip } from "./Clip";
import { CommentaryShort } from "./commentary/CommentaryShort";
import { CommentaryThumb } from "./commentary/CommentaryThumb";
import { totalFrames } from "./commentary/timeline";
import type { CommentaryProps, ThumbProps } from "./commentary/types";
import { parseThumbProps } from "./commentary/thumbValidate";
import { parseCommentaryProps } from "./commentary/validate";
import { FPS, HEIGHT, WIDTH, type Edl } from "./types";
import { durationInFrames, parseEdl } from "./validate";

// Preview props for `remotion studio` (expects public/sample.mp4); real renders always pass
// --props from Python.
const defaultProps: Edl = {
  schema_version: 2,
  source: { path: "sample.mp4", in_s: 0, out_s: 5 },
  layout: "blurred_fill",
  hook: { text: "Nobody expected this", style: "stakes", duration_s: 2 },
  words: [
    { text: "This", start_s: 0.2, end_s: 0.5 },
    { text: "is", start_s: 0.5, end_s: 0.7 },
    { text: "the", start_s: 0.7, end_s: 0.9 },
    { text: "moment", start_s: 0.9, end_s: 1.4 },
    { text: "everything", start_s: 1.6, end_s: 2.2 },
    { text: "changed.", start_s: 2.2, end_s: 2.9 },
  ],
  captions_enabled: true,
  caption_style: "bold_pop",
  progress_bar: true,
  crop: null,
  segments: null,
  cuts: [],
};

// Runs before any frame is rendered: invalid props abort the render here.
const calculateMetadata: CalculateMetadataFunction<Edl> = ({ props }) => {
  const edl = parseEdl(props);
  return { durationInFrames: durationInFrames(edl, FPS), props: edl };
};

// Preview props for the commentary Short (`remotion studio`, expects public/sample.mp4).
const commentaryDefaults: CommentaryProps = {
  schema_version: 1,
  duration_s: 5,
  palette: { name: "yellow", accent: "#FFD400", accent2: "#00E5FF", ink: "#0B0716" },
  segments: [
    {
      kind: "clip",
      src: "sample.mp4",
      at_s: 0,
      duration_s: 5,
      orientation: "landscape",
      credit: "Clip: twitch.tv/example",
    },
  ],
  hook: { text: "Nobody expected this", style: "stakes", duration_s: 2 },
  captions: [],
  callouts: [],
  narration: null,
  duck: { gain: 0.2512, spans: [] },
  sfx: [],
  watermark: null,
  end_card: null,
  progress_bar: true,
  zooms: [],
};

// Validates the props (CommentaryValidationError aborts the render) and sets the length.
const commentaryMetadata: CalculateMetadataFunction<CommentaryProps> = ({ props }) => {
  const parsed = parseCommentaryProps(props);
  return { durationInFrames: totalFrames(parsed, FPS), props: parsed };
};

// Preview props for the thumbnail still (`remotion studio`, expects public/sample.jpg).
const thumbDefaults: ThumbProps = {
  schema_version: 1,
  frame: "sample.jpg",
  orientation: "landscape",
  text: "Five Cops Behind",
  palette: { name: "yellow", accent: "#FFD400", accent2: "#00E5FF", ink: "#0B0716" },
  icon: null,
};

// Validates the props (ThumbValidationError aborts the still).
const thumbMetadata: CalculateMetadataFunction<ThumbProps> = ({ props }) => {
  return { props: parseThumbProps(props) };
};

export const RemotionRoot: React.FC = () => {
  return (
    <>
      <Composition
        id="Clip"
        component={Clip}
        width={WIDTH}
        height={HEIGHT}
        fps={FPS}
        durationInFrames={150}
        defaultProps={defaultProps}
        calculateMetadata={calculateMetadata}
      />
      <Composition
        id="CommentaryShort"
        component={CommentaryShort}
        width={WIDTH}
        height={HEIGHT}
        fps={FPS}
        durationInFrames={150}
        defaultProps={commentaryDefaults}
        calculateMetadata={commentaryMetadata}
      />
      <Still
        id="CommentaryThumb"
        component={CommentaryThumb}
        width={WIDTH}
        height={HEIGHT}
        defaultProps={thumbDefaults}
        calculateMetadata={thumbMetadata}
      />
    </>
  );
};
