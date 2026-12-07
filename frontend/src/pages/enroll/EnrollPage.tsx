import { isAxiosError } from "axios";
import { useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { describeEnrollError, getEnrollment, type Enrollment } from "../../api/enroll";
import { endSession } from "../../api/session";
import { SignedInHeader } from "../../components/SignedInHeader";
import { Page } from "../../components/Page";
import { REPLACE_VOICE_ID, type RecoveringState } from "../RecoverPage";
import { EnrollClosed } from "./EnrollClosed";
import { EnrollDone } from "./EnrollDone";
import { EnrollIntro } from "./EnrollIntro";
import { EnrollRecord } from "./EnrollRecord";
import styles from "../PassagePage.module.css";

type Step = "loading" | "intro" | "record" | "done" | "closed";

// /enroll: the three enrollment steps on one route. Where it starts depends on
// the account: new → intro, part-way → straight back to recording,
// enrolled → done.
export function EnrollPage() {
  const navigate = useNavigate();
  const arrived = useLocation().state as RecoveringState | null;
  const cameFromRecover = arrived?.recovering === true;
  const [replaced, setReplaced] = useState(false);
  const [step, setStep] = useState<Step>("loading");
  const [enrollment, setEnrollment] = useState<Enrollment | null>(null);
  // Finishing replaces the old Voice ID (#20): came from /recover, or the
  // server says so (after a reload, the page's state is gone).
  const recovering = cameFromRecover || enrollment?.replacing === true;
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let current = true;
    getEnrollment()
      .then((status) => {
        if (!current) return;
        setEnrollment(status);
        if (status.status === "enrolled") setStep("done");
        // Only the signup session may record; explain before anyone records.
        else if (status.can_enroll === false) setStep("closed");
        else setStep(status.status === "in_progress" ? "record" : "intro");
      })
      .catch((err) => {
        if (!current) return;
        if (isAxiosError(err) && err.response?.status === 401) {
          endSession();
          navigate("/signin", { replace: true });
          return;
        }
        setError(describeEnrollError(err));
      });
    return () => {
      current = false;
    };
  }, [attempt, navigate]);

  // The session ended on its own (401): forget this tab's note of it.
  function sessionEnded() {
    endSession();
    navigate("/signin", { replace: true });
  }

  function retry() {
    setError("");
    setAttempt((n) => n + 1);
  }

  return (
    <Page header={<SignedInHeader />}>
      {step === "loading" &&
        (error ? (
          <div className={styles.problem}>
            <p className={styles.error} role="alert">
              {error}
            </p>
            <button type="button" className={styles.link} onClick={retry}>
              ↻ Try again
            </button>
          </div>
        ) : (
          <p className={styles.status}>Getting your Voice ID ready…</p>
        ))}
      {step === "intro" && <EnrollIntro onStart={() => setStep("record")} />}
      {step === "record" && enrollment && (
        <EnrollRecord
          enrollment={enrollment}
          onChange={setEnrollment}
          onEnrolled={() => {
            // Only a recording finished here replaces anything; opening the
            // page with a Voice ID already in place is the usual done screen.
            setReplaced(recovering);
            setStep("done");
          }}
          onSignedOut={sessionEnded}
          onClosed={() => setStep("closed")}
          replacing={recovering}
          onRecoveryEnded={() => {
            const state: RecoveringState = { recoveryEnded: true };
            // Back to where it started, Settings wording included (#252).
            navigate(arrived?.fromSettings ? REPLACE_VOICE_ID : "/recover", { replace: true, state });
          }}
        />
      )}
      {step === "done" && (
        <EnrollDone
          replaced={replaced}
          // The server ended every session when the new Voice ID replaced the old one.
          onContinue={replaced ? sessionEnded : () => navigate("/verify")}
        />
      )}
      {step === "closed" && <EnrollClosed />}
    </Page>
  );
}
