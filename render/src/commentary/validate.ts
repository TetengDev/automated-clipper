// Validates CommentaryShort props against the JSON Schema generated from pydantic
// (clipper.commentary.render_plan), plus the cross-field rules of `CommentaryProps._check`
// that JSON Schema cannot express. Keep `semanticErrors` in sync with it.
import Ajv2020 from "ajv/dist/2020.js";
import schema from "../../schema/commentary.schema.json";
import { FPS } from "../types";
import { toFrames } from "./timeline";
import type { CommentaryProps } from "./types";

const TOLERANCE_S = 1e-3;
const EPS = 1e-6;

export class CommentaryValidationError extends Error {
  readonly errors: string[];

  constructor(errors: string[]) {
    // One line, paths and rule messages only: the Python side reads it from stderr.
    super(`invalid commentary props: ${errors.join("; ")}`);
    this.name = "CommentaryValidationError";
    this.errors = errors;
  }
}

type AjvCtor = typeof Ajv2020;
const AjvClass: AjvCtor = (Ajv2020 as unknown as { default?: AjvCtor }).default ?? Ajv2020;
const ajv = new AjvClass({ allErrors: true, useDefaults: true, strict: true });
const validateSchema = ajv.compile(schema);

const escapes = (path: string | null): boolean => path !== null && path.split("/").includes("..");

const semanticErrors = (props: CommentaryProps): string[] => {
  const errors: string[] = [];
  const paths = [
    props.narration,
    ...props.segments.map((s) => (s.kind === "clip" ? s.src : null)),
    ...props.sfx.map((s) => s.src),
    props.watermark?.icon ?? null,
    props.end_card?.icon ?? null,
  ];
  if (paths.some(escapes)) {
    errors.push("a public path must not contain '..' segments");
  }
  let t = 0;
  props.segments.forEach((seg, index) => {
    if (Math.abs(seg.at_s - t) > TOLERANCE_S) {
      errors.push(`segments[${index}]: segments must follow each other`);
    }
    t = seg.at_s + seg.duration_s;
  });
  if (Math.abs(t - props.duration_s) > TOLERANCE_S) {
    errors.push("the segments must fill the Short exactly");
  }
  const spans = [...props.captions, ...props.duck.spans];
  if (spans.some((s) => s.end_s < s.start_s || s.end_s > props.duration_s + EPS)) {
    errors.push("captions and duck spans must end after they start, within the Short");
  }
  props.captions.forEach((line, index) => {
    if (index > 0 && line.start_s < props.captions[index - 1]!.end_s - EPS) {
      errors.push("caption lines must be sorted and must not overlap");
    }
    if (line.words.some((w) => w.end_s < w.start_s)) {
      errors.push(`captions[${index}]: a caption word must end after it starts`);
    }
  });
  const starts = [...props.callouts.map((c) => c.start_s), ...props.sfx.map((s) => s.at_s)];
  if (starts.some((s) => s > props.duration_s)) {
    errors.push("callouts and SFX must start within the Short");
  }
  const card = props.end_card;
  if (card !== null && Math.abs(card.start_s + card.duration_s - props.duration_s) > TOLERANCE_S) {
    errors.push("the end card must cover the end of the Short");
  }
  if (props.hook !== null && props.hook.duration_s > props.duration_s) {
    errors.push("the hook must not outlast the Short");
  }
  errors.push(...zoomErrors(props));
  return errors;
};

/** Mirror of `CommentaryProps._check_zooms`: zooms in time order, apart, each inside one
 * clip segment (on whole frames, as `segmentFrames` cuts them), after the hook card and
 * before the end card, its eases inside it; no upper callout under the hook card. */
const zoomErrors = (props: CommentaryProps): string[] => {
  const errors: string[] = [];
  const clips = props.segments
    .filter((s) => s.kind === "clip")
    .map((s) => [toFrames(s.at_s, FPS), toFrames(s.at_s + s.duration_s, FPS)] as const);
  const hookEnd = props.hook !== null ? props.hook.duration_s : 0;
  const endCard = props.end_card !== null ? toFrames(props.end_card.start_s, FPS) : null;
  let end = -1;
  props.zooms.forEach((z, index) => {
    const last = z.start_frame + z.duration_frames;
    if (z.start_frame < end) {
      errors.push(`zooms[${index}]: zooms must be sorted and must not overlap`);
    }
    end = last;
    if (z.ease_in_frames + z.ease_out_frames > z.duration_frames) {
      errors.push(`zooms[${index}]: a zoom's eases must fit inside it`);
    }
    if (!clips.some(([a, b]) => a <= z.start_frame && last <= b)) {
      errors.push(`zooms[${index}]: a zoom must sit inside one clip segment`);
    }
    if (z.start_frame < toFrames(hookEnd, FPS)) {
      errors.push(`zooms[${index}]: a zoom must not start under the hook card`);
    }
    if (endCard !== null && last > endCard) {
      errors.push(`zooms[${index}]: a zoom must end before the end card`);
    }
  });
  props.callouts.forEach((c, index) => {
    if (c.slot === "upper" && c.start_s < hookEnd - EPS) {
      errors.push(`callouts[${index}]: an upper callout must not show under the hook card`);
    }
  });
  return errors;
};

/** Validate raw props; returns a deep copy. Throws CommentaryValidationError. */
export const parseCommentaryProps = (input: unknown): CommentaryProps => {
  const candidate: unknown = structuredClone(input);
  if (!validateSchema(candidate)) {
    const errors = (validateSchema.errors ?? []).map(
      (e) => `${e.instancePath || "<root>"}: ${e.message ?? "invalid"}`,
    );
    throw new CommentaryValidationError(errors);
  }
  const props = candidate as CommentaryProps;
  const errors = semanticErrors(props);
  if (errors.length > 0) {
    throw new CommentaryValidationError(errors);
  }
  return props;
};
