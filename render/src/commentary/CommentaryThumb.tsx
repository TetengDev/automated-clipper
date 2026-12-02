// The `CommentaryThumb` still (CLP-148b): the custom 9:16 thumbnail of a commentary Short.
// Layers, bottom to top: the frame at the clip's loudest moment, laid out as the Short shows
// it (vertical: full-frame; landscape: the studio v5 window over a blurred copy, the same
// ClipWindow and BackdropBox the Short uses); a dark fade under the words; 2-4 big words in
// the Short's palette with a heavy outline; the small channel icon in the top-left corner.
// Everything that must read stays in the centre 1080x1350 (thumbLayout.ts). No publisher
// art or logos. Props come from clipper.commentary.thumb (validated in Root's
// calculateMetadata).
import type React from "react";
import { AbsoluteFill, Img, staticFile } from "remotion";
import { BackdropBox, backdropFilter } from "../BlurredFill";
import { FONT_STACK, loadFonts } from "../fonts";
import { HEIGHT, WIDTH } from "../types";
import { ClipWindow } from "./ClipLayer";
import {
  ICON_BOX,
  TEXT_BAND,
  THUMB_LINE_HEIGHT,
  THUMB_SHADOW_PX,
  THUMB_STROKE_PX,
  thumbText,
} from "./thumbLayout";
import type { ThumbProps } from "./types";

loadFonts();

const FILL = { width: "100%", height: "100%", objectFit: "cover" } as const;

export const CommentaryThumb: React.FC<ThumbProps> = ({ frame, orientation, text, palette, icon }) => {
  const src = staticFile(frame);
  const words = thumbText(text);
  return (
    <AbsoluteFill style={{ backgroundColor: "#05030a", overflow: "hidden" }}>
      {orientation === "landscape" ? (
        <>
          <BackdropBox>
            <Img src={src} style={{ ...FILL, filter: backdropFilter(0.45) }} />
          </BackdropBox>
          <ClipWindow>
            <Img src={src} style={FILL} />
          </ClipWindow>
        </>
      ) : (
        <Img src={src} style={{ width: WIDTH, height: HEIGHT, objectFit: "cover" }} />
      )}
      <div
        style={{
          position: "absolute",
          left: 0,
          width: WIDTH,
          top: TEXT_BAND.top - 160,
          height: HEIGHT - (TEXT_BAND.top - 160),
          background:
            "linear-gradient(to bottom, rgba(5,3,10,0) 0%, rgba(5,3,10,0.55) 30%, rgba(5,3,10,0.7) 100%)",
        }}
      />
      <div
        data-testid="thumb-text"
        style={{
          position: "absolute",
          left: 0,
          width: WIDTH,
          top: words.top,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          fontFamily: FONT_STACK,
          fontWeight: 900,
          fontSize: words.fontSize,
          lineHeight: THUMB_LINE_HEIGHT,
          color: palette.accent,
          WebkitTextStroke: `${THUMB_STROKE_PX}px ${palette.ink}`,
          paintOrder: "stroke fill",
          textShadow: `0 ${THUMB_SHADOW_PX}px 0 ${palette.accent2}`,
          whiteSpace: "nowrap",
        }}
      >
        {words.lines.map((line, i) => (
          <div key={i} style={{ height: words.fontSize * THUMB_LINE_HEIGHT }}>
            {line}
          </div>
        ))}
      </div>
      {icon !== null ? (
        <Img
          src={staticFile(icon)}
          style={{
            position: "absolute",
            left: ICON_BOX.left,
            top: ICON_BOX.top,
            width: ICON_BOX.size,
            height: ICON_BOX.size,
            borderRadius: "50%",
            boxShadow: "0 0 0 5px #FFFFFF, 0 6px 18px rgba(0,0,0,0.7)",
          }}
        />
      ) : null}
    </AbsoluteFill>
  );
};
