import { Link } from "react-router-dom";
import { Logo } from "../components/Logo";
import { Columns, Page } from "../components/Page";
import { PageHeading } from "../components/PageHeading";
import styles from "./PrivacyPage.module.css";

// The short privacy note linked from sign-up (#170): what's collected, why,
// and for how long. Keep it in step with the backend and posthog.ts.
export function PrivacyPage() {
  return (
    <Page header={<Logo />}>
      <Columns
        aside={
          <div className={styles.heading}>
            <PageHeading
              eyebrow="Privacy note"
              title="What we keep, and why."
              subtitle="VoiceGuard is a student project. We collect only what it needs to sign you in and keep your account safe."
            />
          </div>
        }
      >
        <section className={styles.section} aria-labelledby="privacy-account">
          <h2 id="privacy-account">Your account</h2>
          <p>
            Your name, email address and password. The password is stored only as a one-way hash, never as you typed it.
            We keep these, and your voiceprint, for as long as your account exists. An account whose email address is
            never confirmed is deleted after 24 hours.
          </p>
        </section>

        <section className={styles.section} aria-labelledby="privacy-deleting">
          <h2 id="privacy-deleting">Deleting your account</h2>
          <p>
            You can delete your account at any time from Settings, after a voice check and with your password. It
            deletes your account, your details and your voiceprint straight away, signs you out on every device, and
            can’t be undone. We email you to confirm, if the email can be sent. The security records described below
            stay until they expire after 30 days, and PostHog’s copy as long as the usage information. Neither holds
            your name or email address. Counts of recent attempts on your account are deleted when their time window
            ends, within a day. You can sign up again later with the same address, as a new account.
          </p>
        </section>

        <section className={styles.section} aria-labelledby="privacy-voice">
          <h2 id="privacy-voice">Your voice</h2>
          <p>
            Recordings are used once, to set up your Voice ID or to run a voice check, and then deleted. We keep only an
            encrypted voiceprint. To check the words you read, the recording is sent to OpenAI for transcription. To
            make your voiceprint and check that the voice is live, it is also sent to our voice model service, which
            runs on Hugging Face.
          </p>
        </section>

        <section className={styles.section} aria-labelledby="privacy-security">
          <h2 id="privacy-security">Security records</h2>
          <p>
            Security events, such as sign-ins, lockouts, voice-check results, password resets, Voice ID replacements,
            account deletions and blocked repeated attempts, so we can spot and stop attacks. They hold a coded id instead of
            your account id, never your email or IP address, and are deleted from our database after 30 days. A copy
            also goes to PostHog, under the same coded id, and is kept as long as the usage information below. To
            limit repeated attempts, we count requests from each IP address and for each email address, but for each we
            keep only a code made from it with a server secret, never the address itself, and each count is deleted when
            its time window ends. Our hosting provider’s request logs also record each request’s IP address and
            account id; they’re kept for the hosting plan’s log period, and only the team can see them.
          </p>
        </section>

        <section className={styles.section} aria-labelledby="privacy-analytics">
          <h2 id="privacy-analytics">How the app is used</h2>
          <p>
            Which pages are opened, a few named steps (signing up, setting up Voice ID, voice checks, with how long a
            recording was), microphone problems and errors in the app, so we can see where people get stuck. These go to
            PostHog, under the same coded id, and are kept for up to a year. No clicks, screen recordings, form contents
            or scores. If your browser sends Do Not Track or Global Privacy Control, the app sends none of this.
          </p>
          <p>
            Our server also sends PostHog, under the same coded id, how the service itself is doing. For each voice
            check: which checks passed (never a score), how many tries you have left and whether voice checks were
            then paused, which liveness model checked it, how long it took, and about the recording: its format, its
            size, how much of it was speech and whether it was too loud. The same about each recording made while
            setting up Voice ID, with how many recordings have been accepted and how many are needed. For each of your
            recordings, whether our speech-to-text and voice model services worked, how long they took and which
            model answered. And when a passage you used was refused, and why (for example, already used or expired).
            Separately, without any id, it records whether each email we try to send goes out, and what kind it was.
            Like the security records, this comes from our server, so Do Not Track doesn’t change it. Never the
            recording, what was said or your email.
          </p>
        </section>

        <section className={styles.section} aria-labelledby="privacy-email">
          <h2 id="privacy-email">Emails</h2>
          <p>
            Codes, password reset links and security notices (such as a replaced Voice ID or a deleted account) are sent
            through Resend. Reset links stop working after 30 minutes. If a security notice can’t be sent, the change
            still goes ahead.
          </p>
        </section>

        <Link to="/signup" className={styles.back}>
          Back to sign up
        </Link>
      </Columns>
    </Page>
  );
}
