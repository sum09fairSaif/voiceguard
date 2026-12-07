import { isAxiosError } from "axios";
import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { describeApiError } from "../api/errors";
import { deleteAccount } from "../api/me";
import { endSession } from "../api/session";
import badgeLock from "../assets/icons/badge-lock.svg";
import checkboxTick from "../assets/icons/checkbox-tick.svg";
import { Button } from "../components/Button";
import { Page } from "../components/Page";
import { PageHeading } from "../components/PageHeading";
import { SignedInHeader } from "../components/SignedInHeader";
import { TextField } from "../components/TextField";
import { useMe } from "../hooks/useMe";
import { useStillShown } from "../hooks/useStillShown";
import styles from "./ConfirmEmailPage.module.css";
import own from "./DeleteAccountPage.module.css";

// What the sign-in screen is told once the account is gone.
export type AccountDeletedState = { accountDeleted: true };

const BADGE = { src: badgeLock, width: 15.7, height: 19.7 };

export const PASSWORD_NEEDED = "Enter your password.";
export const WRONG_PASSWORD = "That password isn’t right.";
export const NOT_SURE = "Tick the box to confirm you want to delete your account.";

function lockedFor(retryAfter: unknown): string {
  const minutes = Math.ceil(Number(retryAfter) / 60);
  if (!Number.isFinite(minutes) || minutes <= 0) return "Too many wrong passwords. Please wait a while and try again.";
  return `Too many wrong passwords. Please try again in ${minutes} minute${minutes === 1 ? "" : "s"}.`;
}

// /settings/delete-account (#253). No Figma frame yet: built from the
// confirm-email screen's parts. Only for a session that passed a voice check
// (the account summary answers 403 to a password alone, and useMe sends that
// to the voice check), and the password is typed again. Nothing can be undone.
export function DeleteAccountPage() {
  const navigate = useNavigate();
  const { me, error: loadError } = useMe();
  const [password, setPassword] = useState("");
  const [sure, setSure] = useState(false);
  const [passwordError, setPasswordError] = useState("");
  const [formError, setFormError] = useState("");
  const [busy, setBusy] = useState(false);
  const shown = useStillShown();

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError("");
    if (!password) {
      setPasswordError(PASSWORD_NEEDED);
      return;
    }
    if (!sure) {
      setFormError(NOT_SURE);
      return;
    }
    setBusy(true);
    try {
      await deleteAccount(password);
      // The server ended every session and cleared the cookie.
      endSession();
      const state: AccountDeletedState = { accountDeleted: true };
      navigate("/signin", { replace: true, state });
    } catch (error) {
      if (!shown.current) return;
      setBusy(false);
      const status = isAxiosError(error) ? error.response?.status : undefined;
      if (status === 401) {
        endSession();
        navigate("/signin", { replace: true });
      } else if (status === 403) {
        // The voice-verified part of the session ran out: check the voice again.
        navigate("/verify", { replace: true });
      } else if (status === 400) {
        setPasswordError(WRONG_PASSWORD);
      } else if (status === 423 && isAxiosError(error)) {
        setFormError(lockedFor(error.response?.headers["retry-after"]));
      } else {
        setFormError(describeApiError(error));
      }
    }
  }

  return (
    <Page>
      <SignedInHeader />
      <div className={styles.heading}>
        <PageHeading
          badgeIcon={BADGE}
          eyebrow="Your account"
          title="Delete your account."
          subtitle="This deletes your account, your Voice ID and your details for good, and signs you out everywhere. It can’t be undone."
        />
      </div>

      {loadError && (
        <p className={styles.formError} role="alert">
          {loadError}
        </p>
      )}
      {!me && !loadError && <p className={own.status}>Loading your account…</p>}
      {me && (
        <form className={styles.form} onSubmit={handleSubmit} noValidate>
          <p className={own.account}>
            Deleting <strong>{me.email}</strong>. You can sign up again with this address later, as a new account.
          </p>
          <TextField
            id="password"
            label="Your password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => {
              setPassword(event.target.value);
              setPasswordError("");
            }}
            error={passwordError}
            disabled={busy}
          />

          <label className={own.consent}>
            <input
              type="checkbox"
              className={own.consentInput}
              checked={sure}
              onChange={(event) => {
                setSure(event.target.checked);
                setFormError("");
              }}
              disabled={busy}
            />
            <span className={own.box} aria-hidden="true">
              {sure && <img src={checkboxTick} alt="" width={8.5} height={6.34} />}
            </span>
            <span>I understand my account and Voice ID will be deleted and can’t be brought back.</span>
          </label>

          {formError && (
            <p className={styles.formError} role="alert">
              {formError}
            </p>
          )}

          <div className={styles.submit}>
            <Button type="submit" showArrow={!busy} disabled={busy}>
              {busy ? "Deleting…" : "Delete my account"}
            </Button>
          </div>
        </form>
      )}

      <Link to="/settings" className={styles.secondaryLink}>
        Back to Settings
      </Link>
      <p className={own.kept}>
        A record of security events, like this deletion, is kept for up to 30 days without your name or email
        address. <Link to="/privacy">How we handle your data</Link>
      </p>
    </Page>
  );
}
