import { isAxiosError } from "axios";
import { api } from "./client";
import { describeApiError } from "./errors";

export type Enrollment = {
  status: "not_started" | "in_progress" | "enrolled";
  samples_accepted: number;
  samples_required: number;
  // A fresh phrase to read for the next sample on every call; null once enrolled.
  prompt: string | null;
  // Whether this session may record a Voice ID: only right after signup
  // (or during a one-off grace period). Missing from an older backend,
  // which allowed it.
  can_enroll?: boolean;
  // Whether this session is recording a new Voice ID over the old one (#20).
  // Missing from an older backend.
  replacing?: boolean;
};

export async function getEnrollment(): Promise<Enrollment> {
  const { data } = await api.get<Enrollment>("/api/enroll");
  return data;
}

// Sends one sample. The first one can take a while: the voice model service
// may be waking up as well as Render.
export async function addSample(audio: Blob): Promise<Enrollment> {
  const form = new FormData();
  // The server ignores the filename and reads the format from the type.
  form.append("audio", audio, "sample");
  const { data } = await api.post<Enrollment>("/api/enroll/samples", form, { timeout: 90_000 });
  return data;
}

// Throws away the samples accepted so far. A finished voiceprint stays.
export async function startOver(): Promise<Enrollment> {
  const { data } = await api.delete<Enrollment>("/api/enroll/samples");
  return data;
}

export const ENROLL_MESSAGES = {
  tooShort: "We couldn't hear enough of that one. Read the whole phrase clearly, close to your microphone, and try again.",
  tooLoud: "That one sounded distorted, as if it was too loud. Move a little further from your microphone and try again.",
  inconsistent:
    "That one didn't sound quite like your other samples. Record it again in the same quiet place. If it keeps happening, start over.",
  // Background noise lowers the liveness score of real, live reads (#244), so
  // say that first: most people who see this aren't using a recording.
  notLive:
    "That one didn't sound like someone speaking live. Background noise can cause this, so move somewhere quieter, away from TVs, music or other people talking, and read the phrase straight into your microphone. Recordings and speakers aren't accepted.",
  missingWords: "We didn't catch every word of the phrase. Read all of it, word for word, without skipping any.",
  unreadable: "We couldn't make out that recording. Please record it again.",
  rejected: "That recording didn't work. Please record it again.",
  tooLong: "That recording is too long. Please read just the phrase.",
  format: "Your browser recorded audio in a format we can't use. Please try Chrome or Safari.",
};

// The server says why a sample was rejected (422) in a sentence meant for the
// user. We keep what it says but word it ourselves, like every other message,
// so server text never appears on screen. There are no error codes, so the
// known reasons are recognised by a key phrase.
const REJECTION_REASONS: [RegExp, string][] = [
  [/too short|too quiet/i, ENROLL_MESSAGES.tooShort],
  [/too loud|distorted/i, ENROLL_MESSAGES.tooLoud],
  [/live voice/i, ENROLL_MESSAGES.notLive],
  [/every word/i, ENROLL_MESSAGES.missingWords],
  [/doesn't sound like|does not sound like/i, ENROLL_MESSAGES.inconsistent],
  [/couldn't read|could not read/i, ENROLL_MESSAGES.unreadable],
];

// The server only lets the signup session record a Voice ID (403 otherwise).
export function isEnrollmentClosed(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 403;
}

export function isAlreadyEnrolled(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 409;
}

export function describeEnrollError(error: unknown): string {
  if (isAxiosError(error) && error.response?.status === 422) {
    const detail = error.response.data?.detail;
    if (typeof detail === "string") {
      for (const [pattern, message] of REJECTION_REASONS) {
        if (pattern.test(detail)) return message;
      }
    }
    return ENROLL_MESSAGES.rejected;
  }
  return describeApiError(error, { 413: ENROLL_MESSAGES.tooLong, 415: ENROLL_MESSAGES.format });
}
