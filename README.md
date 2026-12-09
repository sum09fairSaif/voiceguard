# VoiceGuard

[![CI](https://github.com/sum09fairSaif/voiceguard/actions/workflows/ci.yml/badge.svg)](https://github.com/sum09fairSaif/voiceguard/actions/workflows/ci.yml)

Voice-biometric multi-factor authentication with anti-spoofing and deepfake detection.

- **Live app:** https://app.get-voiceguard.tech/
- **Live API:** https://api.get-voiceguard.tech/ (health check at [`/health`](https://api.get-voiceguard.tech/health); the interactive docs are only on a local server, see [Backend](#2-backend))
- Our own domain, `get-voiceguard.tech` (#193), so the app and API share a site for the sign-in cookie (#102) and email can come from our own address. The earlier frontend address, https://voiceguard-nu.vercel.app/, redirects to the app; the earlier API address, https://voiceguard-83cj.onrender.com/, still answers.

> The free hosting tiers sleep when idle, so the first request after a
> while can take up to a minute.

**Contents:** [Problem](#problem-statement) ·
[What it does](#what-it-does) · [Key features](#key-features) ·
[Status](#project-status) · [Demo](#demo) · [How to use it](#how-to-use-it) ·
[Tech stack](#tech-stack) · [Architecture](#architecture) ·
[Local setup](#local-setup) · [Troubleshooting](#troubleshooting) ·
[Scope](#mvp-scope) · [Risks](#top-risks-and-mitigations) ·
[Contributing](#contributing) · [Team](#team-and-mentors)

## Problem statement

Passwords and one-time codes are weak or alarming: codes can be phished or
SIM-swapped, and passwords get reused and leaked. Voice is convenient, but a
plain voiceprint can be beaten by a recording or an AI-generated deepfake.
VoiceGuard verifies a person for app login and for approving sensitive
transactions by checking three things at once on a single short recording:
what they said (the prompted words), who they are (their voiceprint), and
that the voice is live and real (not a replay or a synthetic clone).

## What it does

On enrollment, a user records a few short spoken samples and we build an
encrypted voiceprint (a numeric summary of their voice, not the raw audio).
On each login or transaction approval, the user first enters their password,
then the app shows a short passage to read aloud. We run three checks on
that one recording:

1. **Content check:** did they read the prompted words? (defeats replay of an old clip)
2. **Identity check:** does the voice match the enrolled voiceprint?
3. **Liveness check:** is the audio a live human, not a recording or deepfake?

All three must pass, and the liveness check can veto on its own. Only then is
the login or transaction approved. Raw audio is never stored: it is deleted
as soon as the voiceprint is built or the checks have run.

## Key features

- **Password, then voice:** voice is a second factor on top of a password,
  not a replacement for it. A password alone gives a limited token that can
  only start the voice check; only an approved check (words, voice and
  liveness) gives the short-lived token that opens the account (#153).
- **Single-use passages:** each passage is a random sentence (about 508
  million combinations of the six words that are checked), can be used once,
  and expires after two minutes, so an old recording can't be replayed.
- **Encrypted voiceprints:** only a numeric summary of the voice is kept,
  encrypted at rest. Recordings are never saved.
- **Scores stay on the server:** the identity check answers only pass or
  fail, never its score, so nobody can tune a voice clone against it. A voice
  check's answer doesn't even say which check failed (#112), unless
  `VERIFY_CHECK_DETAILS=true` is set for a demo or debugging (off by default).
- **Security controls:** how VoiceGuard maps to NIST SP 800-53 and SP 800-63B-4,
  control by control, is in [docs/security.md](docs/security.md).
- **Passwords (NIST SP 800-63B-4):** at least 15 characters, no rules about
  which kinds of character, and never a common or breached password, the
  person's own email name, or a simple repeat or sequence.
- **Pause switches:** sign-ups, voice checks and enrollment can each be paused
  in seconds without a redeploy (`backend/scripts/switch.py`); see the
  [runbook](docs/runbook.md) for what to do when something goes wrong.
- **Security events and uptime:** sign-ups, sign-ins, lockouts, enrollment,
  voice-check decisions, password resets, Voice ID recovery and replacement,
  account deletions, sign-outs, rate-limit hits and pause-switch changes are
  recorded for 30 days without personal data (user ids hashed with a server
  key, no emails, addresses or scores), and also sent to PostHog when
  `POSTHOG_API_KEY` is set. With that key, PostHog alone also gets each voice
  check's and enrollment sample's detail (which checks passed, never a score;
  time taken; tries left; how the recording sounded; which models answered)
  and the API's own health: speech-to-text and voice-model calls, outages,
  emails sent or not, warnings, server starts and refused passages or
  sessions, with flood caps (#278, `backend/analytics.py`). An outside monitor (UptimeRobot)
  checks `/health` every 5 minutes and emails an alert when it stops
  answering; a scheduled GitHub check also opens an "API is down" issue (see
  the [runbook](docs/runbook.md)).
- **Browser analytics (#170):** PostHog records page views, a fixed list of
  named steps (with a recording's length, microphone problems and the result
  screen's choice) and front-end errors, under the same keyed stand-in id, never the
  account id. No click capture, recordings, form contents or scores, nothing
  loaded from PostHog, and nothing at all when the browser sends Do Not Track
  or Global Privacy Control. The app's privacy note (`/privacy`) says what's
  kept and for how long.
- **Your own account (#219, #221):** after a passed voice check, Home shows
  the account and its last sign-in; **Activity** lists the account's own
  security events from the last 30 days (what happened and when, never which
  check failed), marking the ones worth a look, such as a wrong password or a
  replaced Voice ID; **Settings** can change the password (through an emailed reset link), replace the Voice
  ID and delete the account.
- **Delete your account (#253):** from Settings, with the password typed
  again. The voiceprint, every record kept for the account and the account
  itself are deleted, every session ends, and the owner is emailed (best
  effort: the deletion still goes ahead if the email can't be sent). What
  stays: the security events (coded id only), until they expire after 30
  days; rate-limit counts for the account, until their time window ends (at
  most a day); and a passage asked for at the very moment of deletion, until
  it expires two minutes later.
- **Abuse limits:** limits per client and per account on every route, so one
  sender is stopped without affecting anyone else. Client addresses and email
  addresses are kept only as a hash made with a server key (#254, #270). 5 wrong passwords within
  15 minutes lock that client out of the account for 30 minutes (20 from
  everyone together lock it for everyone), and a daily budget caps the paid
  speech-to-text calls, from voice checks and enrollment alike.
- **Fallback (#20) and replacing a Voice ID (#252):** after 3 rejected voice
  checks within 30 minutes, voice checks pause for 30 minutes, and the person
  can record a new Voice ID: a 6-digit code is emailed to the account's own
  address, and that session may then record for 30 minutes. Someone who can
  still pass the voice check can do the same from Settings. The old Voice ID
  works until the new one is complete. The code never opens the account: once
  the new Voice ID is saved, every session ends, the owner is emailed (best
  effort), and they sign in and pass a voice check with it.

## Project status

Each row is a user story (see the
[story issues](https://github.com/sum09fairSaif/voiceguard/issues?q=label%3Astory)).

| Story | Backend (API) | Frontend (screens) |
|---|---|---|
| #11 Create an account | ✅ Done | ✅ Done |
| #12 Log in with voice | ✅ Password sign-in with lockout | ✅ Sign-in screen (voice-only sign-in not built) |
| #13 Show a challenge passage | ✅ Done (a random, readable sentence) | ✅ Done |
| #14 Record and submit the attempt | ✅ Done | ✅ Done |
| #15 Content check | ✅ Done (OpenAI Whisper) | — |
| #10 Enroll voice profile | ✅ Done | ✅ Enrollment screens (after signup, or after sign-in until enrolled) |
| #16 Identity check | ✅ Done (SpeechBrain ECAPA) | — |
| #17 Liveness / anti-spoof check | 🟡 XLS-R + AASIST model live (#231); tested on the deployed app (2026-12-08, one team member): every live read passed; of three replays with logged scores, liveness rejected two and the voice match the third; two more failed the words check; not tested against voice clones of our own voices | — |
| #18 Combine the three checks | ✅ All three must pass; liveness can veto | — |
| #19 Result screen with retry | ✅ Counts failed checks; pauses them after 3 | ✅ Done (shows attempts left and the pause) |
| #20 Account recovery (email code) | ✅ Email code, then a new Voice ID replaces the old one | ✅ Offered once voice checks pause; code screen, then recording |
| #103 Welcome screen | — | ✅ Done |
| #109 Forgot / reset password | ✅ Single-use emailed link | ✅ Done |
| #110 Verify email at signup | ✅ Emailed code (on in the live app; a switch, off by default locally) | ✅ Done |
| #153 Session only after the voice check | ✅ Password alone gives a limited token | ✅ Done |
| #159 Sign out, ending the session on the server | ✅ Done | ✅ Done |
| #219 Home and Settings | ✅ Account summary | ✅ Done |
| #221 Activity screen | ✅ The account's own security events | ✅ Done |
| #252 Replace your Voice ID from Settings | ✅ Done | ✅ Done |
| #253 Delete your account from Settings | ✅ Done | ✅ Done |

An enrolled user who reads the passage live in their own voice is approved.
A recording that doesn't sound like a live voice is rejected even when the
voice matches. Without a voiceprint, a correct reading ends as
**"Almost there" (incomplete)**: only the words could be checked.

Treat the liveness check as a strong speed bump, not a guarantee. The model
in use (`aasist-xlsr-tune`, XLS-R + AASIST fine-tuned by the team) has a 9.8%
equal error rate on In-the-Wild, a deepfake set it never trained on; at the
threshold the app uses, 14.4% of those deepfakes still pass. On the team's own
recordings, on the two speakers its threshold wasn't chosen on, it rejected 1
of 20 live reads and let through 1 of 6 replays. Tested on the deployed
app (2026-12-08, one team member's account): every live read passed (6 of 6); of three replays of a recording with logged scores, two were rejected by the liveness check (scores 0.39 and 1.17, pass mark 1.2) and one, a clean recording made to stress-test it, passed it at 1.27 and was rejected by the voice match. Two more replays were rejected by the words check. It hasn't been tested against voice clones of our
own voices. Training tools and results are in
[ml/liveness/README.md](ml/liveness/README.md).

## Demo

**▶️ [Watch the demo video](https://drive.google.com/file/d/14AqnUB6rfSYT_SV3lG3SPtbhkcH2KzDZ/view?usp=drive_link)**
(Google Drive): a walkthrough of VoiceGuard.

<!-- To play the video inside this README instead, edit the README on
GitHub, drag the .mp4 in, and put the https://github.com/user-attachments/assets/...
link it creates on its own line here. GitHub shows that as a video player. -->

## How to use it

1. **New account:** open the [live app](https://app.get-voiceguard.tech/), create an account, then enter the 6-digit code emailed to you.
2. Set up your Voice ID straight away: read three short sentences aloud. You have 30 minutes from confirming your email to do this. (Already have an account? Skip to step 3: signing in sends no code.)
3. Each sign-in: enter your password, then read the sentence on screen aloud (for example "The sleepy tiger polished the rusty lantern near the bridge."): tap the microphone, read, tap again to stop, then **Submit**. Each phrase can be used once and expires after two minutes; **New phrase** gets another.
4. The result screen says whether you're verified, and how many tries are left if not (not which check failed). Once verified, you're on Home, with **Activity** and **Settings** in the tab bar.

You can also call the API directly. For example, with `curl`:

```bash
API=https://api.get-voiceguard.tech
# The session comes back as a cookie (saved in cookies.txt). Requests that
# carry it must say they come from the app, or the API refuses them.
ORIGIN="Origin: https://app.get-voiceguard.tech"

# Create an account. The live API has email verification on, so this answers
# 202 and emails a 6-digit code (with it off: the session cookie right away).
curl -X POST $API/api/auth/signup -H "$ORIGIN" -H "Content-Type: application/json" \
  -d '{"full_name": "Alex Morgan", "email": "alex@example.com", "password": "violet-harbor-lamp-quietly"}'

# Confirm the email with that code. This starts the session (the cookie).
curl -X POST $API/api/auth/email/verify -c cookies.txt -H "$ORIGIN" -H "Content-Type: application/json" \
  -d '{"email": "alex@example.com", "code": "123456"}'

# Get a passage to read.
curl -X POST $API/api/challenge -b cookies.txt -H "$ORIGIN"
# -> {"attempt_id": "...", "passage": "The sleepy tiger polished the rusty lantern near the bridge.", "expires_at": "..."}

# Send a recording of the passage being read.
curl -X POST $API/api/verify -b cookies.txt -c cookies.txt -H "$ORIGIN" \
  -F attempt_id=<attempt_id> -F "audio=@attempt.webm;type=audio/webm"
# -> {"decision": "incomplete", "reason": "...", "content": null, "identity": null,
#     "liveness": null, "attempts_left": ..., ...}
# (content, identity and liveness are filled in only with VERIFY_CHECK_DETAILS=true)
```

### API endpoints

| Method | Path | What it does | Sign-in needed |
|---|---|---|---|
| GET | `/health` | Is the server up? | No |
| POST | `/api/auth/signup` | Create an account; returns a limited token (password only), or 409 if the email is taken. With email verification on: always 202 with the same answer and no token, whether or not the email has an account; a new email gets a 6-digit code, one with an account gets a notice instead. Signing up again replaces an unconfirmed account with the same email | No |
| POST | `/api/auth/email/code` | Email a new confirmation code (`{"email": ...}`) if that email has an account waiting for one; the old code stops working. Always 202 with the same answer; 5 emails per address per hour, counted for every address (429) | No |
| POST | `/api/auth/email/verify` | Confirm the email with the code (`{"email": ..., "code": "123456"}`) and start the session: returns a limited token like sign-in. Works once, expires in 15 min, 5 wrong tries use it up; every failure is the same 400 | No |
| POST | `/api/auth/login` | Sign in with email and password; returns a limited token; locks for 30 min after 5 wrong tries within 15 min | No |
| POST | `/api/auth/logout` | Sign out: ends this sign-in on the server, so its limited and voice-verified tokens both stop working (204) | Any token |
| POST | `/api/auth/password-reset` | Forgot password: emails a single-use reset link (30 min) if the address has an account. Always the same answer (202), account or not; 3 requests per address per hour, 30 from everyone | No |
| POST | `/api/auth/password-reset/check` | Whether a reset link still works, without using it up (204, or 400 if it can't be used) | No (the link) |
| POST | `/api/auth/password-reset/confirm` | Set a new password with the link's token (same rules as signup; 400 if the link expired or was used). Clears the sign-in lockout and ends every session the account had (204); then sign in | No (the link) |
| POST | `/api/challenge` | Get a fresh, single-use passage to read (expires in 2 min); 423 while voice checks are paused | Limited token |
| POST | `/api/verify` | Send a recording of the passage; runs the checks and returns the decision, `attempts_left` and `fallback_required`, plus a voice-verified session (15 min) when approved, set as the cookie (and as `access_token` in the body only while `TOKEN_IN_RESPONSE_BODY` is on; it's off live); 423 while voice checks are paused. Each check's outcome (`content`, `identity`, `liveness`) and a reason naming the failed check only while `VERIFY_CHECK_DETAILS` is on; off, those are `null` and the reason is general | Limited token |
| GET | `/api/enroll` | Enrollment progress, a sentence to read for the next sample, and whether this session may enroll (`can_enroll`) | Limited token |
| POST | `/api/enroll/samples` | Add one voice sample (it must hold every word of the sentence, in order, sound live, and match the earlier samples); the voiceprint is built after 3 good ones. Only the signup session, within 30 min of creating the account; the session that confirmed the email, within 30 min of confirming; or, to replace a Voice ID, the session that confirmed a recovery code, within 30 min of confirming it. Never before the email is confirmed (when verification is on); 403 otherwise | Signup token, the token from confirming the email, or the token of a session that confirmed a recovery code |
| DELETE | `/api/enroll/samples` | Start enrollment over | Limited token |
| POST | `/api/recovery/code` | Email a 6-digit code to replace the Voice ID (202): from Settings with a voice-verified token, or with a limited token while voice checks are paused (409 otherwise, or with no Voice ID yet) | Limited token (paused) or voice-verified token |
| POST | `/api/recovery/verify` | Confirm the code: this session may record a new Voice ID for 30 minutes (through `/api/enroll/samples`). Only in the session that asked for it; a wrong, used or expired code all get the same 400 | Same as above |
| GET | `/api/me` | The account summary (name, email, dates, previous sign-in); 403 with a limited token | Voice-verified token |
| GET | `/api/activity` | The account's own security events from the last 30 days, newest first (at most 50): what happened and when, never why | Voice-verified token |
| DELETE | `/api/account` | Delete the account and everything kept for it (except the records that expire on their own, see [Key features](#key-features)), with the password typed again (`{"password": ...}`); 400 for a wrong one, which counts towards the sign-in lockout. Ends every session and emails the owner (best effort) | Voice-verified token |

**Email verification (#110)** is behind the `EMAIL_VERIFICATION_REQUIRED`
switch: on in the live app, off by default (so locally, unless you set it). When on, an account
can't set up Voice ID, get a passage or run a voice check (403) until its
email is confirmed. The session that confirms may enroll for 30 minutes
afterwards. Unconfirmed accounts are deleted after 24 hours. Accounts made
before verification existed keep working as they are.

With it on, **signup doesn't say whether an email has an account (#111)**:
the answer is the same either way and comes with no token. The session
starts when the emailed code is entered, with the email. Signing in to an
account that never confirmed is answered like a wrong password, so signing
up and then signing in can't tell either.

A password alone gives a **limited token**: it can only start the voice check.
Only an approved voice check (words, voice and liveness) gives a
**voice-verified token**, the only kind that opens the account. Both belong
to one sign-in session; signing out ends the session on the server, so a
copied token stops working too. A password reset, replacing the Voice ID
or deleting the account ends every session of the account the same way.

The token travels in a cookie marked **HttpOnly** (no script on the page can
read the cookie), **Secure** and
**SameSite=Strict**, set by the API at sign-up, sign-in and an approved voice
check, and cleared at sign-out. Requests that change something must come from
one of our own pages (their `Origin` is checked against `ALLOWED_ORIGINS`), so
another site can't act with a signed-in user's cookie. The frontend and API
must share a site for the browser to send the cookie (our own domain:
`app.` and `api.` addresses). The frontend uses only the cookie (#192). With
`TOKEN_IN_RESPONSE_BODY` on (the default), the API also returns the token in
the response body, where a script on the page could read it; it's off on the
live API, so live responses carry no token. An
`Authorization: Bearer` header works whatever that setting says (it's read
before the cookie).

Full request and response details are in the interactive docs at `/docs` on a
local server with `DOCS_ENABLED=true` (they're off on the live API).

## Tech stack

| Layer | Choice |
|---|---|
| Frontend | React + TypeScript, built with Vite |
| Backend | FastAPI (Python 3.11), run with uvicorn |
| Database | MongoDB Atlas (accounts, passages, rate limits, sign-in lockouts) |
| Voiceprints | MongoDB, encrypted with Fernet, one per user |
| Content check | OpenAI Whisper (hosted API, `whisper-1`) |
| Identity check | SpeechBrain ECAPA, in a separate model service on Hugging Face Spaces |
| Liveness check | XLS-R + AASIST, fine-tuned by the team on public spoofing datasets and replays (training in `ml/liveness/`, on Kaggle's free GPUs); runs in the same model service |
| Email | Resend (confirmation codes, reset links, recovery codes and notices) |
| Monitoring | PostHog (security events, analytics), UptimeRobot (down alerts) |
| Hosting | Vercel (frontend), Render (backend), Hugging Face Spaces (model service) |
| CI/CD | GitHub Actions (lint, tests and build on every PR); Vercel and Render deploy `main` automatically |

## Architecture

How the parts connect today:

```mermaid
flowchart LR
    B["Browser<br/>React app on Vercel"] -->|HTTPS + sign-in token| API["Backend<br/>FastAPI on Render"]
    API --> DB[("MongoDB Atlas<br/>accounts, passages,<br/>encrypted voiceprints")]
    API -->|recording| W["OpenAI Whisper<br/>speech to text"]
    API -->|recording| M["Model service<br/>ECAPA (identity) and<br/>XLS-R + AASIST (liveness)<br/>on Hugging Face"]
    API -->|codes and notices| E["Resend<br/>email"]
```

The model service runs separately because the voice models need PyTorch,
which is too large for the backend's free Render instance.

The original design diagram, showing the full planned system including
tools we later swapped out (for example ChromaDB, replaced by encrypted
voiceprints in MongoDB):

![Original architecture design](docs/architecture.png)

## Repository layout

```
backend/        FastAPI app: accounts, passages, voice checks, enrollment
  routers/      one file per group of endpoints
  scripts/      team tools: pause switches, one-off cleanups, test emails
  tests/        pytest tests (run against a fake in-memory database)
frontend/       React + TypeScript app (Vite)
model-service/  voice-embedding service, deployed as a Hugging Face Space
ml/liveness/    liveness model: datasets, preprocessing, training and scoring
docs/           security controls, runbook, architecture diagram
.github/        CI workflow and pull request template
LICENSE         MIT license
```

## Local setup

### Prerequisites

- **Python 3.11**, the version CI and Render use. Newer versions may fail to install the pinned packages (3.14 does). Check with `python --version`; on Windows, `py -3.11` picks 3.11 if you have several.
- **Node.js 22 or newer**, with npm.
- **ffmpeg**, only if you run the model service or its tests.
- Accounts for the features you want to try (see the next section).

### 1. Clone and create your `.env`

```bash
git clone https://github.com/sum09fairSaif/voiceguard.git
cd voiceguard
cp .env.example .env        # Windows (cmd): copy .env.example .env
```

Fill in `.env`. It is git-ignored: never commit it.

| Setting | Needed for | How to get it |
|---|---|---|
| `MONGO_URI` | Everything except `/health` | Create a free cluster on [MongoDB Atlas](https://www.mongodb.com/atlas), then **Connect → Drivers** and copy the connection string. Allow your IP under **Network Access**. |
| `JWT_SECRET` | Everything except `/health` | Any long random string: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `OPENAI_API_KEY` | `/api/verify` (content check) and enrollment (every-word check) | [platform.openai.com](https://platform.openai.com/api-keys). Each check, and each enrollment sample that passes the sound checks, is a paid call. |
| `VOICEPRINT_KEY` | Enrollment and identity check | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` (run after installing the backend) |
| `EMBEDDING_SERVICE_URL`, `EMBEDDING_SERVICE_TOKEN` | Enrollment and identity check | Your model service's address and token (step 3). |

Every other setting has a working default. Without the OpenAI or model
service settings, the app still runs; those checks answer "temporarily
unavailable" instead.

### 2. Backend

```bash
cd backend
python -m venv venv            # use: py -3.11 -m venv venv  if 3.11 isn't your default
source venv/bin/activate       # Windows: venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn main:app --reload --port 8000
```

Open http://localhost:8000/health. You should see
`{"status":"ok","service":"voiceguard-api"}`. For the interactive API docs at
http://localhost:8000/docs, set `DOCS_ENABLED=true` in `.env` first. More detail: [backend/README.md](backend/README.md).

### 3. Model service (optional: only for enrollment and the identity check)

Run it locally or deploy it as a Hugging Face Space. Both are described in
[model-service/README.md](model-service/README.md). Then set
`EMBEDDING_SERVICE_URL` and `EMBEDDING_SERVICE_TOKEN` in `.env`.

### 4. Frontend

In a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open the address it prints (usually http://localhost:5173). It talks to
the backend at http://localhost:8000. To use a different backend, copy
`frontend/.env.example` to `frontend/.env.local` and change
`VITE_API_BASE_URL` (Vite reads settings from `frontend/`, not the root).

### Running the tests

None of the test suites need a database or API keys.

Run each line from the repository root:

```bash
cd backend && python -m pytest && ruff check .         # backend
cd frontend && npm test && npm run lint                # frontend
cd model-service && python -m pytest && ruff check .   # model service (needs ffmpeg)
cd ml/liveness && python -m pytest                     # liveness data and training tools
```

Each Python folder has its own `requirements-dev.txt` to install first. CI
runs the tests, lint and the frontend build on every pull request.

## Troubleshooting

| Problem | Fix |
|---|---|
| `pip install` fails building packages | Use Python 3.11 (`py -3.11 -m venv venv` on Windows). Newer versions, such as 3.14, have no ready-built packages for some pins. |
| `/health` works but other calls answer 503 "The service is temporarily unavailable" | `MONGO_URI` or `JWT_SECRET` is missing from `.env` (the server log names the missing setting), or the database can't be reached (check `MONGO_URI`, and that your IP is allowed under **Network Access** in Atlas). An unreachable database gives the same message, and the log doesn't name a setting for it. |
| Voice checks answer "Voice checks are temporarily unavailable" | `OPENAI_API_KEY` (content check, enrollment), `VOICEPRINT_KEY` (enrollment, identity check) or the model service settings (identity check, enrollment) are missing, or the model service is asleep: try again in a minute. |
| The browser shows a CORS error | Add the frontend's address (e.g. `http://localhost:5173`) to `ALLOWED_ORIGINS` in `.env`, then restart the backend. |
| A change answers 403 "This request didn't come from VoiceGuard" | The page's address isn't in `ALLOWED_ORIGINS`: add it (local development: `http://localhost:5173`) and restart the backend. |
| The frontend talks to the wrong backend | Set `VITE_API_BASE_URL` in `frontend/.env.local` (not the root `.env`) and restart `npm run dev`. |
| Model service tests fail with "ffmpeg not found" | Install ffmpeg, or set `FFMPEG_BINARY` to the full path of an ffmpeg file. `pip install imageio-ffmpeg` provides one; print its path with `python -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"`. |
| The microphone doesn't start | Allow microphone access for the site in the browser. Browsers only allow it on `https://` or `localhost`. |
| The first request to the live app takes a minute | The free hosting sleeps when idle; later requests are quick. |

## MVP scope

- Enroll a voice profile (record samples, build and store an encrypted voiceprint)
- Log in by reading a prompted passage aloud
- The three-check verification pipeline (content, identity, liveness)
- A clear pass / fail result screen with a retry path
- Basic account and session handling

## Out of scope (not in the MVP)

- Authenticating live phone callers into a call center
- Native mobile app (the app is web only)
- Languages other than English
- On-device (offline) verification

## Success criteria

- A user can enroll a voice profile end to end.
- A user can log in by reading a prompted passage, and the three checks run.
- A known replay clip is rejected by the content or liveness check.
- The frontend and backend are both deployed and reachable at public URLs.
- The team can run the whole thing locally from the instructions in this repo.

## External services and accounts

- **MongoDB Atlas:** database
- **OpenAI API:** speech-to-text for the content check (paid per call; capped per user by rate limits)
- **Hugging Face Spaces:** hosts the model service (free ZeroGPU hardware)
- **Kaggle:** free GPUs for training the liveness model (not needed to run the app)
- **Vercel:** frontend hosting
- **Render:** backend hosting
- **Resend:** sending email
- **PostHog:** security event dashboards and browser analytics (optional)
- **UptimeRobot:** down alerts for the API
- **Name.com:** the `get-voiceguard.tech` domain and its DNS
- **Cloudflare:** Render serves the API through it (not a team account); it adds the `CF-Connecting-IP` header the API reads for per-client limits

## Top risks and mitigations

1. Liveness / deepfake detection may not generalize to new attack types.
   Mitigation: start from a published anti-spoofing model, test on a
   dataset kept out of training (In-the-Wild) and, once collected, on our
   own recordings, and treat liveness as a veto so a weak pass never
   approves on its own.
2. Voice data is sensitive. Mitigation: store only encrypted voiceprints,
   never raw audio, and keep secrets out of the repo via environment variables.
3. Paid speech-to-text calls could be abused. Mitigation: per-client and
   per-user limits on passages and checks, per-client and overall caps on new
   accounts, a daily budget, and one log line per call.
4. The three-month timeline is tight for a small team. Mitigation: ship the
   skeleton in Sprint 0, then build one user story per feature branch behind
   passing CI.

## Contributing

Branches, commit messages and pull requests follow
[CONTRIBUTING.md](CONTRIBUTING.md). Every pull request goes into `dev`,
fills in the [pull request template](.github/pull_request_template.md), and
needs one approving review and green CI before it merges. New work starts
as an issue from the [user story or bug report templates](.github/ISSUE_TEMPLATE).

More detail on each part:
[backend](backend/README.md) · [frontend](frontend/README.md) ·
[model service](model-service/README.md) · [liveness model](ml/liveness/README.md) ·
[security controls](docs/security.md) · [runbook](docs/runbook.md)

## Team and mentors

| Name | Role |
|---|---|
| Sumehra Saif | Technical Innovator & Backend Engineer |
| Nicole Debow | UX Designer |
| Tulika Roy | UX Designer |
| Gabriel Ginsberg | Technical Teammate & Frontend Engineer |
| **Technical mentors** | |
| Sesha Varanasi | Technical mentor |
| Duo Xu | Technical mentor |
| Parth Sabhadiya | Technical mentor |
| Drew Abram | Technical mentor |
| Chaitanya Challa | Technical mentor |

*BU Spark! XC475 Technology Innovation Fellowship, Fall 2026*

## License

[MIT](LICENSE)
