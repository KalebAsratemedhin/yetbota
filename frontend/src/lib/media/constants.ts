/** Default max clip length — mirrors content-service / FR-022. */
export const DEFAULT_MAX_CLIP_SEC = 10;

/**
 * Encoded clips aim this far under the max. MP4/AAC output runs slightly past
 * `-t` (audio frame padding), and the server rejects anything over the limit.
 */
export const CLIP_DURATION_HEADROOM_SEC = 0.15;

export const CLIP_ENGINE_CDN =
  "https://cdn.jsdelivr.net/npm/@ffmpeg/core@0.12.10/dist/esm";
