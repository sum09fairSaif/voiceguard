# Security controls

How VoiceGuard maps to [NIST SP 800-53 Rev. 5](https://csrc.nist.gov/pubs/sp/800/53/r5/upd1/final)
security controls and to [NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html)
for authentication. The Moderate baseline was used as a **reference** while
hardening the app; VoiceGuard is a student project and is **not certified** against
either standard, and the list below isn't a complete baseline.

**Status** in each table:

| Status | Means |
|---|---|
| Live | Released to `main`, which app.get-voiceguard.tech and api.get-voiceguard.tech deploy from |
| Next release | Merged into `dev`, not yet released to `main` |
| In review (#n) | Built and tested, in pull request #n |
| Planned | Tracked as an issue, not built yet |
| Partly | Covers part of the control; the row says what's missing |

## Authentication model (NIST SP 800-63B-4)

A sign-in needs two things: **something you know** (a password) and **something
you are** (your voice, read live). SP 800-63B-4 only accepts a biometric as part
of multi-factor authentication when it's bound to a physical authenticator
(something you have), so under 63B-4 a password plus a voice check is not a
two-factor sign-in: the voice check is VoiceGuard's own extra check on top of the
password. The steps below map the parts 63B-4 does cover (the password, email
codes, sessions and reset links).

1. **Password.** At least 15 characters, up to 72 bytes; no rules about which kinds
   of character it must contain. The whole password is checked against a bundled
   list of common and breached passwords, the person's own email name and the app's
   name, and simple repeats and sequences, and the person is told which rule it
   broke. Stored only as a bcrypt hash. *(Live.)*
2. **A confirmed email address.** Signing up emails a 6-digit code; until it's
   entered, the account can't set up a Voice ID, and unconfirmed accounts are
   deleted after 24 hours. With confirmation on, signing up answers the same way
   whether or not the address already has an account. *(Live.)*
3. **A limited session.** A correct password gives a short-lived token (60 minutes)
   that can only start the voice check: ask for a passage, submit it, or set up a
   Voice ID. *(Live.)*
4. **The voice check.** The person reads a random, single-use passage aloud within
   two minutes. Three checks run on the recording: the words match the passage, the
   voice matches the account's voiceprint, and the recording sounds like a live
   person rather than a replay or a synthetic voice. All three must pass; liveness
   can veto. The answer is only approved, rejected, or incomplete (no Voice ID
   yet), never which check failed, while `VERIFY_CHECK_DETAILS` is off (the default).
   *(Live. A liveness model trained to tell replays from live reads, with a pass
   mark chosen from the team's own recordings, is in the next release: #232, for #231 and #142.)*
5. **A voice-verified session.** Only an approved check gives the token that opens
   the account (15 minutes). It records both factors (`amr: ["pwd", "voice"]`).
   *(Live.)*
6. **Setting up a Voice ID** is only possible within 30 minutes of signing up, or of
   confirming the email address in the session that confirmed it, so nobody who
   later learns the password can attach their own voice. A finished Voice ID can't
   be replaced with a password alone. *(Live.)*
7. **Where the session is kept.** The server sets the session as an HttpOnly,
   Secure, SameSite=Strict cookie, so page scripts can't read it. *(Live on the
   server; the app relying on the cookie alone is in the next release, #192 for #102.)*
8. **Signing out** ends the whole sign-in on the server: both of its tokens stop
   working everywhere. *(Live.)*
9. **Forgotten password.** A single-use reset link is emailed to the account's
   address; it works for 30 minutes, only the newest one works, and only a hash of
   it is stored. Setting a new password ends every session the account had and
   clears the sign-in lockout. Asking for a link answers the same way whether or
   not the address has an account. *(Live.)*

Voice scores never leave the server (only the decision), so they can't be used to
tune a cloned voice. This holds while `VERIFY_CHECK_DETAILS` is off, which is the
default; turned on for testing, the answer includes each check's result and score.
Recordings are never stored; voiceprints are stored encrypted.

## Access Control (AC)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| AC-3 Access enforcement | Every protected route checks a signed token; the account itself needs a voice-verified one (403 for a password alone) | `security.py` (`get_current_user_id`, `get_verified_user_id`) | `test_tokens.py`, `test_account.py` | Live |
| AC-7 Unsuccessful logon attempts | Repeated wrong passwords lock that client out of the account; a higher per-account ceiling stops guessing spread over many addresses. Repeated rejected voice checks pause voice checks for the account. The lockouts, and the per-address counters for email codes and reset requests, keep each email address only as a keyed hash (HMAC-SHA-256 with a key derived from `JWT_SECRET`, one label per purpose), so a copy of the database can't be matched against a list of addresses; the rows from before that change are deleted once, right after the deploy | `routers/auth.py`, `routers/password_reset.py`, `login_lockout.py`, `voice_attempts.py`, `keyed_hash.py`, `scripts/clear_address_counters.py` | `test_login.py`, `test_login_lockout.py`, `test_verify.py`, `test_keyed_hash.py`, `test_clear_address_counters.py` | Live; keyed email hashes in the next release (#270) |
| AC-9 Previous logon notification | After a full sign-in, the account screen shows when the account last signed in, so a sign-in the user doesn't recognise can be spotted | `routers/account.py` (`GET /api/me`), `pages/AccountPage.tsx` | `test_account.py`, `AccountPage.test.tsx` | Live |
| AC-9(1) Unsuccessful logons | An Activity screen lists the account's own security events from the last 30 days (what happened and when, never why), including wrong passwords typed for it by anyone, and lockouts | `audit.py`, `GET /api/activity`, `pages/ActivityPage.tsx` | `test_activity.py`, `ActivityPage.test.tsx` | Partly, next release (#223): the control asks for a notice at sign-in; the Activity screen lists the attempts but only when the user opens it |
| AC-12 Session termination | Tokens expire (60 min limited, 15 min voice-verified); sign-out ends the session on the server; a password reset or deleting the account ends every session the account had | `security.py`, `sessions.py`, `POST /api/auth/logout`, `routers/password_reset.py` | `test_sessions.py`, `test_password_reset.py` | Live |

## Audit and Accountability (AU)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| AU-2 / AU-3 Event logging and content | Sign-ups, email confirmations, sign-ins (success, failure, lockout), sign-outs, enrollment and voice-check decisions are recorded with a time, the event, a user id hashed with a server key, and, where there is one, a reason word (why a sign-in failed or locked, why an enrollment sample was refused, which check decided a voice check). No emails, addresses, passwords, tokens, audio or scores. The same events go to the analytics service for dashboards | `audit.py` | `test_audit.py` | Live; password resets in the next release (#224) |
| AU-9 Protection of audit information | Records can only hold a fixed set of fields; user ids are hashed with a server key, so they can't be traced back without it | `audit.py` | `test_audit.py` | Live |
| AU-11 Audit record retention | The database copy is kept 30 days, then deleted automatically. The copy sent to the analytics service (PostHog, when its key is set) follows PostHog's own retention | `audit.py`, `db.py` (TTL index) | `test_audit.py` | Live |

**Operational events (#278).** Besides the security events, the API sends the
analytics service events about how it is running: each speech-to-text and
model-service call (what it was for, ok / unreadable / unavailable, and how
long it took), each 503 and which part was down (speech-to-text, the voice
model, email, the speech-to-text budget, a missing setting, the database, or a
part paused on purpose),
each email sent or not sent (what it was for and why not), health warnings
(a pause switch unreadable, client addresses missing, a security event not
saved; each at most once every 10 minutes), a passage refused (expired, used,
replaced or not found), a signed-in request refused (expired, invalid, ended,
account gone, a voice check against a replaced Voice ID, or from another
site; refusals and outages at most 60 a minute of each kind, so a flood can't crowd out the security events) and each start of the API with the deployed commit. A voice check's
event also carries, to the analytics service only, whether each of the three
checks passed, how long it took, tries left, whether it paused voice checks,
and the recording's format, size, seconds of speech and share of clipped
audio, so a replay that fails both the words and liveness shows as both.
These go to the analytics service only, never to the database copy or the
Activity screen. Each event takes only listed fields, each a yes/no, a number
or a short code word (checked as it's sent, so an email address, a sentence
or a token can't pass), never a score or a transcript, and only the route as
written in the code, never the path the client sent; the user is the
same keyed stand-in id. Recording never waits on the network or fails a
request (`audit.measure`, `test_operational_events.py`).

## Configuration Management (CM)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| CM-3 Configuration change control | Every change goes through a pull request with CI; `dev` and `main` are protected branches; `dev` needs an approving review and an up-to-date branch | GitHub branch protection, `.github/workflows/ci.yml` | CI on every PR | Live |
| CM-6 Configuration settings | Settings come from the environment with safe defaults; invalid values stop the server at startup rather than running misconfigured | `config.py` | Settings tests across the suite | Live |
| CM-7 Least functionality | Interactive API docs are off unless explicitly turned on; each workflow's token gets only what it needs: read-only for CI, plus writing issues for the uptime check (`uptime.yml`) and writing scan results for CodeQL (`codeql.yml`); the browser may only use the microphone on our own pages | `main.py`, `.github/workflows/*.yml`, `frontend/vercel.json` | `test_hardening.py`, `securityHeaders.test.ts` | Live |

## Contingency Planning (CP)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| CP-2 Contingency plan | A runbook covers where to look, pausing parts of the app, rotating each secret and who to tell | `docs/runbook.md` | n/a | Live; updates in the next release (#216, #230) |

## Identification and Authentication (IA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| IA-2(2) Multi-factor authentication (non-privileged accounts) | Password plus a voice check with liveness; only both together open the account. Under SP 800-63B-4 a voice match alone doesn't count as a factor (see Authentication model) | `routers/verify.py`, `decision.py`, `security.py` | `test_verify.py`, `test_decision.py`, `test_tokens.py` | Live; the replay-trained liveness model in the next release (#232) |
| IA-5 Authenticator management | A first voiceprint can be set up only right after signing up or confirming the email, so someone who later learns the password can't attach their own voice. Replacing one can't be done with a password alone: it needs a single-use code emailed to the account's own address, plus either a voice-verified session (password and voice, from Settings, as SP 800-63B-4 asks before binding a new authenticator) or, after repeated failed voice checks pause them, the password session. The code works only in the session that asked for it and for the same reason (Settings or paused). The old voiceprint keeps working until the new one is complete; then every session ends and the owner is emailed. Reset links are single-use, expire in 30 minutes and are stored only as a hash; email codes expire in 15 minutes with a limited number of tries | `enrollment_window.py`, `routers/enroll.py`, `recovery.py`, `routers/recovery.py`, `password_reset.py`, `email_verification.py` | `test_enrollment_window.py`, `test_enroll.py`, `test_recovery.py`, `test_password_reset.py`, `test_email_verification.py` | Live |
| IA-5(1) Password-based authentication | 15+ characters, no composition rules, whole-password check against common/breached/context words and patterns, reason shown, bcrypt storage | `password_policy.py`, `schemas.py`, `security.py` | `test_password_policy.py`, `test_signup.py` | Live |
| IA-11 Re-authentication | A voice-verified session lasts 15 minutes, then the voice check is needed again | `security.py` | `test_tokens.py` | Live |

## Incident Response (IR)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| IR-4 Incident handling | Sign-ups, voice checks and enrollment can each be paused within 30 seconds, without a redeploy; each change records who and why | `switches.py`, `scripts/switch.py` | `test_switches.py`, `test_switch_script.py` | Live; pausing sign-ups also pauses email confirmation in the next release (#226, for #217) |
| IR-8 Incident response plan | The runbook, plus a team rota kept outside the repo | `docs/runbook.md` | n/a | Live |

## Risk Assessment (RA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| RA-5 Vulnerability monitoring and scanning | Dependabot proposes dependency updates; CI checks every dependency list for known vulnerabilities. For Python (pip-audit) it fails on any that hasn't been accepted with a written reason in `.github/pip-audit-accepted.txt`; for the frontend (`npm audit --audit-level=high`) it fails on high and critical ones, lets low and moderate ones pass, and has no accepted list; CodeQL scans the Python and TypeScript | `.github/dependabot.yml`, `.github/workflows/ci.yml`, `codeql.yml`, `.github/pip-audit-accepted.txt` | CI | Live |

## System and Services Acquisition (SA)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SA-11 Developer testing | Every change ships with tests for the normal path and abuse cases; CI runs backend, model-service, ML and frontend tests, lint and build on every PR | `.github/workflows/ci.yml`, `*/tests/` | CI | Live |

## System and Communications Protection (SC)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SC-5 Denial-of-service protection | Request bodies are capped in size and must arrive within 30 seconds; per-client limits on signing up, sending and entering email codes, signing in, new passages, voice checks and enrollment samples; per-account (or per-address) limits on sending email codes, new passages, voice checks (plus a daily cap), enrollment samples and reset requests; an overall cap on sign-ups and on reset requests; a daily cap on paid speech-to-text calls, from voice checks and enrollment alike. Clients are counted, and locked out of sign-in, by their address hashed with a server key (HMAC-SHA-256, a key derived from `JWT_SECRET` under its own label), so neither the counters nor the lockouts keep an address, and one can't be read back from a copy of the database by hashing every IPv4 address (#254) Not limited yet: checking and using a reset link, the account and activity screens, signing out, enrollment status and clearing samples | `body_limit.py`, `rate_limit.py`, `client_address.py`, `transcription_budget.py`, `routers/*.py` | `test_body_limit.py`, `test_client_address.py`, `test_client_limits.py`, `test_transcription_budget.py` | Live; keyed address hash in the next release (#254) |
| SC-8 Transmission confidentiality | HTTPS only: the hosting platforms terminate TLS, the frontend's host (Vercel) sends HSTS by default (two years), and the page upgrades any plain request. The API's host doesn't send HSTS | Hosting; `frontend/vercel.json` (the upgrade) | `securityHeaders.test.ts` (the upgrade); HSTS checked by hand on the live site | Live |
| SC-13 Cryptographic protection | bcrypt for passwords, HMAC-SHA256 signed tokens, Fernet (AES-128-CBC + HMAC) for stored voiceprints, SHA-256 hashes for reset links | `security.py`, `voiceprints.py`, `password_reset.py` | `test_signup.py`, `test_tokens.py`, `test_voiceprints.py`, `test_password_reset.py` | Live |
| SC-18 Mobile code | A Content Security Policy lets the page run only its own scripts, and connect only to our API and the analytics ingest address; it can't be framed by another site | `frontend/vercel.json` | `securityHeaders.test.ts` | Live |
| SC-23 Session authenticity | Tokens are signed and carry an id, a session id, an issuer and an audience; any edit breaks the signature; signed-out sessions, and those of deleted accounts, are refused. The session cookie is HttpOnly, Secure and SameSite=Strict | `security.py`, `sessions.py`, `session_cookie.py` | `test_tokens.py`, `test_sessions.py`, `test_cookie_session.py` | Live; the app relying on the cookie alone in the next release (#192) |
| SC-28 Protection of information at rest | Voiceprints are encrypted; recordings are never stored; passwords are hashed | `voiceprints.py`, `audio_upload.py` | `test_voiceprints.py`, `test_enroll.py` | Live |

## System and Information Integrity (SI)

| Control | What VoiceGuard does | Where | Tested in | Status |
|---|---|---|---|---|
| SI-4 System monitoring | Security events and operational events (service outcomes and timings, outages, emails, health warnings, refused sessions and passages, restarts; see Audit and Accountability) feed an analytics dashboard; front-end errors and the sign-up → voice-check funnel are reported under a keyed stand-in id, never the account id, with session recording off and nothing sent when the browser asks not to be tracked | `audit.py`, `frontend/src/posthog.ts` | `test_audit.py`, `test_operational_events.py`, `posthog.test.ts` | Live; operational events in the next release (#278) |
| SI-4(5) System-generated alerts | An outside monitor checks `/health` every 5 minutes and emails an alert when the API stops answering and when it's back; a scheduled GitHub check opens an "API is down" issue as a backup | UptimeRobot, `.github/workflows/uptime.yml` | `test_uptime_check.py` | Live; documented in the next release (#230) |
| SI-10 Information input validation | Every request body is validated against a schema; uploads are checked for type and size; passages are single-use | `schemas.py`, `audio_upload.py`, `challenges.py` | `test_signup.py`, `test_enroll.py`, `test_challenge.py` | Live |
| SI-11 Error handling | Errors return plain messages without internals; the server's text is never shown as-is in the app | `main.py`, `frontend/src/api/errors.ts` | `test_*` (error cases), `errors.test.ts` | Live |
| SI-12 Information management and retention | An owner can delete their account from Settings, in a voice-verified session with the password typed again (wrong ones count towards the sign-in lockout). The voiceprint goes first, then every per-account record, then the account; every session ends and the owner is emailed. Security events (coded id only) stay until they expire after 30 days; unconfirmed accounts are deleted after 24 hours | `account_deletion.py`, `routers/account.py` (`DELETE /api/account`), `pages/DeleteAccountPage.tsx` | `test_delete_account.py`, `DeleteAccountPage.test.tsx` | Live in the next release (#253) |

## Not yet built

In review: account recovery for someone who can't pass the voice check (#234,
for #20). In the next release: the Activity screen (#223 and #237, for #221 and
#235), the replay-trained liveness model (#232, for #231), password resets as
security events (#224) and checking a reset link as soon as it opens (#225, for
#109).
