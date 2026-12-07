import { useState } from "react";
import { Link } from "react-router-dom";
import rowArrow from "../assets/icons/row-arrow.svg";
import { Logo } from "../components/Logo";
import { Columns, Page } from "../components/Page";
import { PageHeading } from "../components/PageHeading";
import { TabBar } from "../components/TabBar";
import { useMe } from "../hooks/useMe";
import { useSignOut } from "../hooks/useSignOut";
import { REPLACE_VOICE_ID } from "./RecoverPage";
import styles from "./SettingsPage.module.css";

const DAY = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

// Settings, from Figma 19:545. Only what the server supports today: the
// design's "Voice sign in" and "Security notifications" come when they have
// something behind them. "Replace Voice ID" (the design's "Manage Voice ID",
// #252) records a new one after an emailed code. "Change password" uses the
// emailed reset link, which also signs the account out everywhere. "Delete
// account" (#253) confirms with the password on its own screen.
export function SettingsPage() {
  const { me, error } = useMe();
  const signOut = useSignOut();
  const [leaving, setLeaving] = useState(false);

  function handleSignOut() {
    setLeaving(true);
    void signOut();
  }

  return (
    <Page header={<Logo />} footer={<TabBar />}>
      <Columns
        align="start"
        aside={
          <>
            <div className={styles.heading}>
              <PageHeading
                showBadge={false}
                eyebrow="You’re in control"
                title="Make it yours."
                subtitle="Your account. Your preferences. Your peace of mind."
              />
            </div>

            {error && (
              <p className={styles.error} role="alert">
                {error}
              </p>
            )}
            {!me && !error && <p className={styles.status}>Loading your account…</p>}
            {me && (
              <section className={styles.profile} aria-label="Your account">
                <span className={styles.avatar} aria-hidden="true">
                  {me.full_name.trim().charAt(0).toUpperCase()}
                </span>
                <span className={styles.profileText}>
                  <span className={styles.name}>{me.full_name}</span>
                  <span className={styles.email}>{me.email}</span>
                </span>
              </section>
            )}
          </>
        }
      >
        {me && (
          <section aria-labelledby="settings-security">
            <h2 id="settings-security" className={styles.sectionTitle}>
              Security
            </h2>
            <ul className={styles.rows}>
              <li className={styles.row}>
                <span>Voice ID</span>
                <span className={styles.value}>
                  {me.enrolled_at ? `Set up ${DAY.format(new Date(me.enrolled_at))}` : "Not set up"}
                </span>
              </li>
              {me.enrolled_at && (
                <li className={styles.row}>
                  {/* Only a voice-verified session gets this far (the account
                      summary answers 403 to a password alone). */}
                  <Link to={REPLACE_VOICE_ID} className={styles.rowLink}>
                    <span>Replace Voice ID</span>
                    <img src={rowArrow} alt="" width={11.12} height={8.29} />
                  </Link>
                </li>
              )}
              <li className={styles.row}>
                <Link to="/forgot-password" className={styles.rowLink}>
                  <span>Change password</span>
                  <img src={rowArrow} alt="" width={11.12} height={8.29} />
                </Link>
              </li>
              <li className={styles.row}>
                <Link to="/settings/delete-account" className={styles.rowLink}>
                  <span>Delete account</span>
                  <img src={rowArrow} alt="" width={11.12} height={8.29} />
                </Link>
              </li>
            </ul>
          </section>
        )}

        <button type="button" className={styles.signOut} onClick={handleSignOut} disabled={leaving}>
          {leaving ? "Signing out…" : "Sign out"}
        </button>
      </Columns>
    </Page>
  );
}
