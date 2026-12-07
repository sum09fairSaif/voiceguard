import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { deleteAccount, getMe, type Me } from "../api/me";
import { isSignedIn } from "../api/session";
import { apiError, networkError } from "../test/apiError";
import { signInForTest } from "../test/session";
import { DeleteAccountPage, NOT_SURE, PASSWORD_NEEDED, WRONG_PASSWORD } from "./DeleteAccountPage";

// Never talk to a real server in tests.
vi.mock("../api/me", () => ({ getMe: vi.fn(), deleteAccount: vi.fn() }));
const mockGetMe = vi.mocked(getMe);
const mockDelete = vi.mocked(deleteAccount);

const ME: Me = {
  full_name: "Sam Doe",
  email: "sam@example.com",
  created_at: "2026-11-01T09:00:00Z",
  enrolled_at: "2026-11-02T10:00:00Z",
  previous_sign_in_at: null,
};

function SignInStandIn() {
  const state = useLocation().state as { accountDeleted?: boolean } | null;
  return <p>sign-in screen {state?.accountDeleted ? "(account deleted)" : ""}</p>;
}

function renderPage() {
  render(
    <MemoryRouter initialEntries={["/settings/delete-account"]}>
      <Routes>
        <Route path="/settings/delete-account" element={<DeleteAccountPage />} />
        <Route path="/settings" element={<p>settings screen</p>} />
        <Route path="/signin" element={<SignInStandIn />} />
        <Route path="/verify" element={<p>voice check screen</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

async function fillIn(user: ReturnType<typeof userEvent.setup>, password = "correct-horse-battery", tick = true) {
  await user.type(await screen.findByLabelText("Your password"), password);
  if (tick) await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "Delete my account" }));
}

beforeEach(() => {
  signInForTest();
  mockGetMe.mockReset().mockResolvedValue(ME);
  mockDelete.mockReset().mockResolvedValue(undefined);
});

describe("DeleteAccountPage", () => {
  it("says what will happen and which account", async () => {
    renderPage();

    expect(screen.getByRole("heading", { name: "Delete your account." })).toBeInTheDocument();
    expect(screen.getByText(/can’t be undone/)).toBeInTheDocument();
    expect(await screen.findByText("sam@example.com")).toBeInTheDocument();
    expect(screen.getByText(/kept for up to 30 days/)).toBeInTheDocument();
  });

  it("deletes with the password, then signs out and says so", async () => {
    const user = userEvent.setup();
    renderPage();

    await fillIn(user);

    expect(mockDelete).toHaveBeenCalledWith("correct-horse-battery");
    expect(await screen.findByText("sign-in screen (account deleted)")).toBeInTheDocument();
    expect(isSignedIn()).toBe(false);
  });

  it("needs the password and the box ticked before sending anything", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: "Delete my account" }));
    expect(screen.getByText(PASSWORD_NEEDED)).toBeInTheDocument();

    await fillIn(user, "correct-horse-battery", false);
    expect(screen.getByRole("alert")).toHaveTextContent(NOT_SURE);
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("says when the password is wrong, and stays signed in", async () => {
    mockDelete.mockRejectedValue(apiError(400));
    const user = userEvent.setup();
    renderPage();

    await fillIn(user, "wrong-horse-battery");

    expect(await screen.findByText(WRONG_PASSWORD)).toBeInTheDocument();
    expect(screen.getByLabelText("Your password")).toHaveAttribute("aria-invalid", "true");
    expect(isSignedIn()).toBe(true);
  });

  it("says how long to wait after too many wrong passwords", async () => {
    mockDelete.mockRejectedValue(apiError(423, {}, { "retry-after": "600" }));
    const user = userEvent.setup();
    renderPage();

    await fillIn(user, "wrong-horse-battery");

    expect(await screen.findByRole("alert")).toHaveTextContent("Too many wrong passwords. Please try again in 10 minutes.");
  });

  it("sends a session without a voice check to the voice check first", async () => {
    mockGetMe.mockRejectedValue(apiError(403));
    renderPage();

    expect(await screen.findByText("voice check screen")).toBeInTheDocument();
  });

  it("sends a session whose voice check ran out while here to the voice check", async () => {
    mockDelete.mockRejectedValue(apiError(403));
    const user = userEvent.setup();
    renderPage();

    await fillIn(user);

    expect(await screen.findByText("voice check screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(true);
  });

  it("goes to sign in when the session has ended", async () => {
    mockDelete.mockRejectedValue(apiError(401));
    const user = userEvent.setup();
    renderPage();

    await fillIn(user);

    expect(await screen.findByText("sign-in screen")).toBeInTheDocument();
    expect(isSignedIn()).toBe(false);
  });

  it("says when VoiceGuard can't be reached, and keeps the form", async () => {
    mockDelete.mockRejectedValue(networkError());
    const user = userEvent.setup();
    renderPage();

    await fillIn(user);

    expect(await screen.findByRole("alert")).toHaveTextContent(/can't reach voiceguard/i);
    expect(screen.getByRole("button", { name: "Delete my account" })).toBeEnabled();
  });

  it("goes back to Settings", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole("link", { name: "Back to Settings" }));

    expect(screen.getByText("settings screen")).toBeInTheDocument();
  });
});
