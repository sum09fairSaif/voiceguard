import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { logOut } from "../api/auth";
import { isSignedIn } from "../api/session";
import { signInForTest } from "../test/session";
import type { VerifyResult } from "../api/verify";
import { NOT_VERIFIED } from "../utils/resultWording";
import { track } from "../posthog";
import { ResultPage } from "./ResultPage";

vi.mock("../posthog", () => ({ track: vi.fn() }));

vi.mock("../api/auth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/auth")>()),
  logOut: vi.fn().mockResolvedValue(undefined),
}));

function result(overrides: Partial<VerifyResult> = {}): VerifyResult {
  return {
    decision: "incomplete",
    reason: "server text that must not be shown",
    content: { passed: true, score: 1, matched: 6, total: 6 },
    identity: "not_enrolled",
    liveness: "not_checked",
    attempts_left: 3,
    fallback_required: false,
    ...overrides,
  };
}

function renderResult(state?: { result: VerifyResult }) {
  render(
    <MemoryRouter initialEntries={[{ pathname: "/result", state }]}>
      <Routes>
        <Route path="/result" element={<ResultPage />} />
        <Route path="/verify" element={<p>passage screen</p>} />
        <Route path="/account" element={<p>account screen</p>} />
        <Route path="/signin" element={<p>sign-in screen</p>} />
        <Route path="/recover" element={<p>recover screen</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

function checkRow(label: string) {
  const row = within(screen.getByRole("list", { name: "Checks" }))
    .getAllByRole("listitem")
    .find((item) => item.textContent?.startsWith(label));
  if (!row) throw new Error(`no ${label} row`);
  return row;
}

describe("Result page", () => {
  it("confirms access for an approved check", () => {
    renderResult({ result: result({ decision: "approved", identity: "passed", liveness: "passed" }) });

    expect(screen.getByRole("heading", { name: "You’re in. Securely." })).toBeInTheDocument();
    expect(screen.getByText("Identity confirmed")).toBeInTheDocument();
    expect(checkRow("Live speaker")).toHaveTextContent("Confirmed");
  });

  it("explains a failed check and which part failed", () => {
    renderResult({
      result: result({ decision: "rejected", content: { passed: false, score: 0.33, matched: 2, total: 6 } }),
    });

    expect(screen.getByRole("heading", { name: "That didn’t match." })).toBeInTheDocument();
    expect(screen.getByText(/words didn’t match the phrase/)).toBeInTheDocument();
    expect(checkRow("Words")).toHaveTextContent("2/6 words");
  });

  it("shows each check for a partly verified result", () => {
    renderResult({ result: result() });

    expect(screen.getByRole("heading", { name: "Almost there." })).toBeInTheDocument();
    expect(checkRow("Words")).toHaveTextContent("6/6 words");
    expect(checkRow("Voice")).toHaveTextContent("Not set up yet");
    expect(checkRow("Live speaker")).toHaveTextContent("Not checked yet");
  });

  it("never shows the server's own text", () => {
    renderResult({ result: result({ decision: "rejected" }) });

    expect(screen.queryByText(/server text/)).not.toBeInTheDocument();
  });

  it("goes back for a new passage on Try again", async () => {
    signInForTest();
    renderResult({ result: result() });

    await userEvent.setup().click(screen.getByRole("button", { name: /try again/i }));

    expect(screen.getByText("passage screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it("continues to the account after an approved check, keeping the session", async () => {
    signInForTest();
    renderResult({
      result: result({ decision: "approved", identity: "passed", liveness: "passed", access_token: "voice-verified" }),
    });

    await userEvent.setup().click(screen.getByRole("button", { name: /continue to home/i }));

    expect(screen.getByText("account screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it.each([
    ["approved", /continue to home/i, "home"],
    ["incomplete", /try again/i, "retry"],
  ] as const)("counts which button a %s result's screen got (#278)", async (decision, button, action) => {
    signInForTest();
    vi.mocked(track).mockClear();
    renderResult({ result: result({ decision, identity: "passed", liveness: "passed" }) });

    await userEvent.setup().click(screen.getByRole("button", { name: button }));

    expect(vi.mocked(track)).toHaveBeenCalledExactlyOnceWith("result_action", { action, decision });
  });

  it("shows the attempts left after a rejection", () => {
    renderResult({ result: result({ decision: "rejected", identity: "failed", attempts_left: 1 }) });

    expect(screen.getByText(/1 attempt left/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /try again/i })).toBeInTheDocument();
  });

  it("offers no retry once voice checks are paused", async () => {
    signInForTest();
    renderResult({
      result: result({ decision: "rejected", identity: "failed", attempts_left: 0, fallback_required: true }),
    });

    expect(screen.getByRole("heading", { name: "Voice checks are paused." })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /try again/i })).not.toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole("button", { name: /done/i }));
    expect(screen.getByText("sign-in screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(false);
  });

  it("offers recording a new Voice ID once voice checks are paused (#20)", async () => {
    signInForTest();
    renderResult({
      result: result({ decision: "rejected", identity: "failed", attempts_left: 0, fallback_required: true }),
    });

    await userEvent.setup().click(screen.getByRole("link", { name: "Record a new Voice ID" }));

    expect(screen.getByText("recover screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it("doesn't offer a new Voice ID after an ordinary rejection", () => {
    renderResult({ result: result({ decision: "rejected", identity: "failed", attempts_left: 2 }) });

    expect(screen.queryByRole("link", { name: "Record a new Voice ID" })).not.toBeInTheDocument();
  });

  it("goes back to the passage screen when there's no result to show", () => {
    renderResult();

    expect(screen.getByText("passage screen")).toBeInTheDocument();
  });

  it("ends the session on the server when finishing with Done, which clears the cookie", async () => {
    signInForTest();
    renderResult({
      result: result({ decision: "rejected", identity: "failed", attempts_left: 0, fallback_required: true }),
    });

    await userEvent.setup().click(screen.getByRole("button", { name: /^done$/i }));

    expect(await screen.findByText("sign-in screen")).toBeInTheDocument();
    expect(vi.mocked(logOut)).toHaveBeenCalled();
    expect(isSignedIn()).toBe(false);
  });

  it("offers sign-out on the result screen", () => {
    renderResult({ result: result() });

    expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  });
  it("shows only the outcome when the server hides the check details (#112)", () => {
    renderResult({
      result: result({ decision: "rejected", content: null, identity: null, liveness: null, attempts_left: 2 }),
    });

    expect(screen.getByRole("heading", { name: "That didn’t match." })).toBeInTheDocument();
    expect(screen.getByText(NOT_VERIFIED)).toBeInTheDocument();
    expect(screen.getByText("2 attempts left.")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Checks" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /try again/i })).toBeInTheDocument();
  });
});
