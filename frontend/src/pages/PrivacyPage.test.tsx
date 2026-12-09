import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { PrivacyPage } from "./PrivacyPage";

// The note is a promise to users, so what it says is checked here (#170).
function renderPage() {
  render(
    <MemoryRouter>
      <PrivacyPage />
    </MemoryRouter>,
  );
}

describe("Privacy note", () => {
  it("names every service a recording is sent to", () => {
    renderPage();

    expect(screen.getByText(/sent to OpenAI for transcription/)).toBeInTheDocument();
    expect(screen.getByText(/runs on Hugging Face/)).toBeInTheDocument();
  });

  it("says security records also go to PostHog, not only that they're deleted after 30 days", () => {
    renderPage();

    expect(screen.getByText(/deleted from our database after 30 days/)).toHaveTextContent(/copy also goes to PostHog/);
  });

  it("says IP addresses are counted only as a code made with a server secret (#254)", () => {
    renderPage();

    expect(screen.getByText(/deleted from our database after 30 days/)).toHaveTextContent(
      /keep only a code made from it with a server secret, never the address itself/,
    );
  });

  it("says email addresses are counted the same way (#270)", () => {
    renderPage();

    expect(screen.getByText(/deleted from our database after 30 days/)).toHaveTextContent(
      /each IP address and for each email address, but for each we keep only a code/,
    );
  });

  it("says what the server sends about voice checks and never a score or the recording (#278)", () => {
    renderPage();

    const usage = screen.getByRole("region", { name: "How the app is used" });
    expect(usage).toHaveTextContent(/which checks passed \(never a score\)/);
    expect(usage).toHaveTextContent(/Never the recording, what was said or your email/);
    expect(usage).toHaveTextContent(/microphone problems/);
    // Every field and event the server sends is listed (#278).
    for (const sent of [
      /how many tries you have left/,
      /whether voice checks were then paused/,
      /which liveness model checked it/,
      /its size/,
      /how many recordings have been accepted and how many are needed/,
      /which model answered/,
      /when a passage you used was refused/,
      /without any id, it records whether each email/,
    ]) {
      expect(usage).toHaveTextContent(sent);
    }
    // Do Not Track stops the app's part, not the server's: the note mustn't say otherwise.
    expect(usage).toHaveTextContent(/the app sends none of this/);
    expect(usage).toHaveTextContent(/Do Not Track doesn’t change it/);
    expect(usage).not.toHaveTextContent(/none of this is collected/);
  });

  it("says the hosting provider's request logs record IP addresses and account ids", () => {
    renderPage();

    expect(screen.getByRole("region", { name: "Security records" })).toHaveTextContent(
      /request logs also record each request’s IP address and account id/,
    );
  });

  it("says security notices are emailed too, best effort", () => {
    renderPage();

    const emails = screen.getByRole("region", { name: "Emails" });
    expect(emails).toHaveTextContent(/security notices/);
    expect(emails).toHaveTextContent(/can’t be sent, the change still goes ahead/);
  });

  it("names the newer security events, as examples", () => {
    renderPage();

    expect(screen.getByRole("region", { name: "Security records" })).toHaveTextContent(
      /such as sign-ins, .*Voice ID replacements, account deletions/,
    );
  });

  it("says what about a deleted account outlasts it, and for how long", () => {
    renderPage();

    const deleting = screen.getByRole("region", { name: "Deleting your account" });
    expect(deleting).toHaveTextContent(/if the email can be sent/);
    expect(deleting).toHaveTextContent(/Counts of recent attempts on your account are deleted .* within a day/);
  });

  it("says how deleting an account works and what is kept, and gives no address that might not be read", () => {
    renderPage();

    const deleting = screen.getByRole("region", { name: "Deleting your account" });
    expect(deleting).toHaveTextContent(/from Settings/);
    expect(deleting).toHaveTextContent(/can’t be undone/);
    expect(deleting).toHaveTextContent(/30 days/);
    expect(deleting).toHaveTextContent(/PostHog/);
    expect(screen.queryByText(/isn’t available yet/)).not.toBeInTheDocument();
    expect(screen.queryByText(/@/)).not.toBeInTheDocument();
  });
});
