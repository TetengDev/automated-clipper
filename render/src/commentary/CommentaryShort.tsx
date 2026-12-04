// The `CommentaryShort` composition (CLP-148a): streamer clips first, our commentary on top.
// Layers, bottom to top: the timeline of clips (full-frame or over a blurred fill, with
// face zooms at loud reactions, CLP-148b) and script cards; credit chips; callout stamps
// (moved up off a zoomed face); the hook card; the end card (overlay on the last 1.5 s);
// captions (white streamer, yellow us); the progress bar; the watermark.
// Audio: each clip's own track, ducked under our lines and the end card; the narration;
// the SFX. Loudness is mastered afterwards (clipper.render.finalize_commentary, -13 LUFS).
// Props come from clipper.commentary.render_plan (validated in Root's calculateMetadata).
import type React from "react";
import { useMemo } from "react";
import { AbsoluteFill, Audio, Sequence, staticFile, useVideoConfig } from "remotion";
import { loadFonts } from "../fonts";
import { HookCard } from "../HookCard";
import { ProgressBar } from "../ProgressBar";
import { CalloutStamp, CreditChip, ScriptCard } from "./Cards";
import { ClipLayer } from "./ClipLayer";
import { DualCaptions } from "./DualCaptions";
import { EndCard } from "./EndCard";
import { calloutCenterY } from "./layout";
import { SfxTrack } from "./Sfx";
import { segmentFrames, toFrames } from "./timeline";
import type { CommentaryProps } from "./types";
import { Watermark } from "./Watermark";

loadFonts();

export const CommentaryShort: React.FC<CommentaryProps> = (props) => {
  const { fps } = useVideoConfig();
  const frames = useMemo(() => segmentFrames(props.segments, fps), [props.segments, fps]);
  const endCard = props.end_card;
  return (
    <AbsoluteFill style={{ backgroundColor: "#05030a" }}>
      {props.segments.map((seg, i) => {
        const f = frames[i]!;
        return (
          <Sequence key={`seg-${i}`} from={f.from} durationInFrames={f.durationInFrames}>
            {seg.kind === "clip" ? (
              <ClipLayer segment={seg} duck={props.duck} zooms={props.zooms} fromFrame={f.from} />
            ) : (
              <ScriptCard text={seg.text} palette={props.palette} />
            )}
          </Sequence>
        );
      })}
      {props.segments.map((seg, i) => {
        const f = frames[i]!;
        return seg.kind === "clip" ? (
          <Sequence key={`credit-${i}`} from={f.from} durationInFrames={f.durationInFrames} layout="none">
            <CreditChip text={seg.credit} durationInFrames={f.durationInFrames} />
          </Sequence>
        ) : null;
      })}
      {props.callouts.map((c, i) => {
        const from = toFrames(c.start_s, fps);
        const duration = Math.max(1, toFrames(c.start_s + c.duration_s, fps) - from);
        return (
          <Sequence key={`callout-${i}`} from={from} durationInFrames={duration} layout="none">
            <CalloutStamp
              text={c.text}
              durationInFrames={duration}
              tilt={i % 2 ? 4 : -4}
              centerY={calloutCenterY(c.slot)}
            />
          </Sequence>
        );
      })}
      {props.hook !== null ? <HookCard hook={props.hook} /> : null}
      {endCard !== null ? (
        <Sequence
          from={toFrames(endCard.start_s, fps)}
          durationInFrames={Math.max(
            1,
            toFrames(endCard.start_s + endCard.duration_s, fps) - toFrames(endCard.start_s, fps),
          )}
        >
          <EndCard channel={endCard.channel} icon={endCard.icon} palette={props.palette} />
        </Sequence>
      ) : null}
      <DualCaptions captions={props.captions} />
      {props.progress_bar ? <ProgressBar color={props.palette.accent} /> : null}
      {props.watermark !== null ? <Watermark {...props.watermark} /> : null}
      {props.narration !== null ? <Audio src={staticFile(props.narration)} /> : null}
      <SfxTrack sfx={props.sfx} />
    </AbsoluteFill>
  );
};
