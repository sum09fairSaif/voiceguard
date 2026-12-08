import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { requestChallenge, type Challenge } from "../api/challenge";
import { logOut } from "../api/auth";
import { isSignedIn } from "../api/session";
import { signInForTest } from "../test/session";
import { submitAttempt, type VerifyResult } from "../api/verify";
import { RECORDER_MESSAGES } from "../hooks/useRecorder";
import { apiError, networkError } from "../test/apiError";
import { installFakeMicrophone, removeFakeMicrophone } from "../test/fakeMicrophone";
import { track } from "../posthog";
import { PassagePage } from "./PassagePage";
import { ResultPage } from "./ResultPage";

// Never talk to a real server in tests; keep the real error messages.
vi.mock("../api/challenge", () => ({ requestChallenge: vi.fn() }));
vi.mock("../api/verify", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/verify")>()),
  submitAttempt: vi.fn(),
}));
vi.mock("../api/auth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/auth")>()),
  logOut: vi.fn(),
}));
// Analytics off unless a test turns it on.
const analytics = vi.hoisted(() => ({ on: false }));
vi.mock("../posthog", () => ({
  default: { capture: vi.fn(), identify: vi.fn(), reset: vi.fn() },
  track: vi.fn(),
  get isPostHogConfigured() {
    return analytics.on;
  },
}));
const mockChallenge = vi.mocked(requestChallenge);
const mockSubmit = vi.mocked(submitAttempt);

function challenge(id: string): Challenge {
  return {
    attempt_id: id,
    passage: `passage ${id}`,
    expires_at: new Date(Date.now() + 120_000).toISOString(),
  };
}

const INCOMPLETE: VerifyResult = {
  decision: "incomplete",
  reason: "The passage was read correctly, but this account has no voiceprint yet and the liveness check isn't built yet.",
  content: { passed: true, score: 1, matched: 6, total: 6 },
  identity: "not_enrolled",
  liveness: "not_checked",
  attempts_left: 3,
  fallback_required: false,
};

let microphone: ReturnType<typeof installFakeMicrophone>;

function renderFlow() {
  render(
    <MemoryRouter initialEntries={["/verify"]}>
      <Routes>
        <Route path="/verify" element={<PassagePage />} />
        <Route path="/result" element={<ResultPage />} />
        <Route path="/signin" element={<p>sign-in screen</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

async function recordClip(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByText("“Passage a1”");
  await user.click(screen.getByRole("button", { name: "Start recording" }));
  await user.click(await screen.findByRole("button", { name: "Stop recording" }));
  await screen.findByText("Recording ready");
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

beforeEach(() => {
  microphone = installFakeMicrophone();
  mockChallenge.mockReset().mockResolvedValueOnce(challenge("a1")).mockResolvedValue(challenge("a2"));
  mockSubmit.mockReset();
});

afterEach(() => {
  removeFakeMicrophone();
});

describe("Recording and submitting", () => {
  it("records, checks, and shows the result", async () => {
    const reply = deferred<VerifyResult>();
    mockSubmit.mockReturnValue(reply.promise);
    const user = userEvent.setup();
    renderFlow();

    await recordClip(user);
    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(screen.getByRole("button", { name: /checking your voice/i })).toBeDisabled();
    const [audio, attemptId] = mockSubmit.mock.calls[0];
    expect(attemptId).toBe("a1");
    expect((audio as Blob).size).toBeGreaterThan(0);

    reply.resolve(INCOMPLETE);
    expect(await screen.findByText("Almost there.")).toBeInTheDocument();
    expect(screen.getByText("Not set up yet")).toBeInTheDocument();
  });

  it("swaps in the voice-verified token from an approved check", async () => {
    signInForTest();
    mockSubmit.mockResolvedValue({
      ...INCOMPLETE,
      decision: "approved",
      identity: "passed",
      liveness: "passed",
      access_token: "voice-verified",
    });
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(await screen.findByText("You’re in. Securely.")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it("records the outcome and shows the result when the check details are hidden", async () => {
    analytics.on = true;
    mockSubmit.mockResolvedValue({
      ...INCOMPLETE,
      decision: "rejected",
      reason: "We couldn't verify you. Please try again with a new passage.",
      content: null,
      identity: null,
      liveness: null,
      attempts_left: 2,
    });
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    try {
      await user.click(screen.getByRole("button", { name: /submit/i }));

      expect(await screen.findByText("That didn’t match.")).toBeInTheDocument();
      // How long the clip was, in whole seconds as the screen counted (#278).
      expect(vi.mocked(track)).toHaveBeenCalledWith("voice_verification_submitted", {
        recording_seconds: expect.any(Number),
      });
      expect(vi.mocked(track)).toHaveBeenCalledWith("voice_verification_completed", {
        decision: "rejected",
        identity: null,
        liveness: null,
        content_passed: null,
      });
    } finally {
      analytics.on = false;
    }
  });

  it("keeps the password's token when the check isn't approved", async () => {
    signInForTest();
    mockSubmit.mockResolvedValue({ ...INCOMPLETE, access_token: null });
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(await screen.findByText("Almost there.")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it("ignores a voice-check answer that arrives after the screen was left", async () => {
    signInForTest();
    const reply = deferred<VerifyResult>();
    mockSubmit.mockReturnValue(reply.promise);
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);
    await user.click(screen.getByRole("button", { name: /submit/i }));

    // Signing out (or anything else) takes the user off the screen meanwhile.
    vi.mocked(logOut).mockResolvedValue();
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    await screen.findByText("sign-in screen");
    reply.resolve({ ...INCOMPLETE, decision: "approved", access_token: "late-token" });
    await Promise.resolve();

    expect(screen.getByText("sign-in screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(false);
  });

  it("lets you record again before submitting", async () => {
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /record again/i }));

    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
    expect(mockSubmit).not.toHaveBeenCalled();
  });

  it("clears the recording when you get a new phrase", async () => {
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /new phrase/i }));

    expect(await screen.findByText("“Passage a2”")).toBeInTheDocument();
    expect(screen.queryByText("Recording ready")).not.toBeInTheDocument();
    expect(screen.getByText("Tap to start recording")).toBeInTheDocument();
  });

  it.each([
    [apiError(400), "This phrase has expired or was already used. Get a new phrase and try again."],
    [apiError(422), "We couldn't make out the recording. Get a new phrase and record again."],
    [apiError(503), "VoiceGuard is temporarily unavailable. Please try again shortly."],
    [networkError(), "Can't reach VoiceGuard. Check your connection and try again."],
  ])("asks for a new phrase when the passage may be used up (%#)", async (error, message) => {
    mockSubmit.mockRejectedValue(error);
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: /get a new phrase/i }));
    expect(await screen.findByText("“Passage a2”")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
  });

  it.each([
    [apiError(413), "That recording is too long. Please read just the phrase."],
    [apiError(415), "Your browser recorded audio in a format we can't use. Please try Chrome or Safari."],
    [apiError(429, {}, { "retry-after": "120" }), "Too many attempts. Please try again in 2 minutes."],
  ])("keeps the same phrase when it wasn't used up (%#)", async (error, message) => {
    mockSubmit.mockRejectedValue(error);
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);

    await user.click(screen.getByRole("button", { name: /try again/i }));
    expect(screen.getByText("“Passage a1”")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeEnabled();
  });

  it("stops at the pause when the submit is refused because checks are paused", async () => {
    mockSubmit.mockRejectedValue(apiError(423, {}, { "retry-after": "900" }));
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Voice checks are paused after too many failed attempts. Please try again in 15 minutes.",
    );
    expect(screen.queryByRole("button", { name: /try again|new phrase|submit|record again/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();
    expect(screen.queryByText(/expires in/i)).not.toBeInTheDocument();
    expect(mockChallenge).toHaveBeenCalledTimes(1);
  });

  it("offers a new phrase again once a pause from a submit is over", async () => {
    mockSubmit.mockRejectedValue(apiError(423, {}, { "retry-after": "1" }));
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);
    await user.click(screen.getByRole("button", { name: /submit/i }));
    await screen.findByText(/Voice checks are paused after/);

    expect(await screen.findByText(/available again/, {}, { timeout: 3000 })).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: /get a new phrase|new phrase/i })[0]);
    expect(await screen.findByText("“Passage a2”")).toBeInTheDocument();
  });

  it("hides the recorded clip's actions when a new phrase is refused by a pause", async () => {
    mockChallenge.mockReset().mockResolvedValueOnce(challenge("a1")).mockRejectedValueOnce(apiError(423, {}, { "retry-after": "900" }));
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /new phrase/i }));

    expect(await screen.findByText("Voice checks are paused")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /record again|submit/i })).not.toBeInTheDocument();
  });

  it("sends a signed-out user back to sign in", async () => {
    signInForTest();
    mockSubmit.mockRejectedValue(apiError(401));
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    await user.click(screen.getByRole("button", { name: /submit/i }));

    expect(await screen.findByText("sign-in screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(false);
  });

  it("explains a blocked microphone", async () => {
    microphone.getUserMedia.mockRejectedValue(new DOMException("no", "NotAllowedError"));
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");

    await user.click(screen.getByRole("button", { name: "Start recording" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(RECORDER_MESSAGES.denied);
    expect(screen.getByRole("button", { name: /try again/i })).toBeInTheDocument();
  });

  it("can't record before a passage has arrived", async () => {
    mockChallenge.mockReset().mockReturnValue(new Promise(() => {}));
    renderFlow();

    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();
  });

  it("can't record or submit once the passage has expired", async () => {
    mockChallenge.mockReset().mockResolvedValue({
      attempt_id: "a1",
      passage: "passage a1",
      expires_at: new Date(Date.now() + 1500).toISOString(),
    });
    const user = userEvent.setup();
    renderFlow();
    await recordClip(user);

    expect(await screen.findByText("This phrase has expired.", {}, { timeout: 3000 })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /submit/i })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: /record again/i }));
    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();
  });

  it("doesn't allow a new phrase while recording", async () => {
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");

    await user.click(screen.getByRole("button", { name: "Start recording" }));
    await screen.findByRole("button", { name: "Stop recording" });

    expect(screen.getByRole("button", { name: /new phrase/i })).toBeDisabled();
  });

  it("shows that it's waiting while the browser asks for the microphone", async () => {
    microphone.getUserMedia.mockReturnValue(new Promise(() => {}));
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");

    await user.click(screen.getByRole("button", { name: "Start recording" }));

    expect(screen.getByText("Waiting for your microphone…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start recording" })).toBeDisabled();
  });

  it("goes back to ready after a microphone problem", async () => {
    microphone.getUserMedia.mockRejectedValueOnce(new DOMException("no", "NotFoundError"));
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");
    await user.click(screen.getByRole("button", { name: "Start recording" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(RECORDER_MESSAGES.noMicrophone);

    await user.click(screen.getByRole("button", { name: /try again/i }));

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("Tap to start recording")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Start recording" }));
    expect(await screen.findByRole("button", { name: "Stop recording" })).toBeInTheDocument();
  });

  it("won't change the phrase while recording, even once it has expired", async () => {
    mockChallenge.mockReset().mockResolvedValue({
      attempt_id: "a1",
      passage: "passage a1",
      expires_at: new Date(Date.now() + 1500).toISOString(),
    });
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");
    await user.click(screen.getByRole("button", { name: "Start recording" }));
    await screen.findByRole("button", { name: "Stop recording" });

    expect(await screen.findByText("This phrase has expired.", {}, { timeout: 3000 })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /get a new phrase/i })).toBeDisabled();
    expect(mockChallenge).toHaveBeenCalledTimes(1);
  });

  it("won't change the phrase while waiting for microphone permission", async () => {
    microphone.getUserMedia.mockReturnValue(new Promise(() => {}));
    const user = userEvent.setup();
    renderFlow();
    await screen.findByText("“Passage a1”");

    await user.click(screen.getByRole("button", { name: "Start recording" }));

    expect(screen.getByRole("button", { name: /new phrase/i })).toBeDisabled();
  });
});
