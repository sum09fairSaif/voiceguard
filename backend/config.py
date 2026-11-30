import math
import os
from datetime import UTC, datetime

from dotenv import load_dotenv

# Read the local .env file (if there is one) into environment variables.
load_dotenv()


class NotConfigured(RuntimeError):
    """A setting the server needs (e.g. MONGO_URI) is missing. Answered
    with a 503 rather than a crash; the log names the missing setting."""


MONGO_URI = os.getenv("MONGO_URI", "")
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "voiceguard")

# Websites allowed to call this API from a browser (CORS), comma-separated.
# The default covers the live frontend: our own domain (#193) and, until
# everyone has moved to it, the Vercel address.
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    # Production only by default; local development adds http://localhost:5173
    # in its .env (see .env.example). An allowed origin can send requests
    # that carry the sign-in cookie, so the list is kept to our own pages.
    for origin in os.getenv(
        "ALLOWED_ORIGINS", "https://app.get-voiceguard.tech,https://voiceguard-nu.vercel.app"
    ).split(",")
    if origin.strip()
]
# Also allowed: Vercel's preview deployments of the frontend (one per
# branch and commit), whose addresses all end in our Vercel team's name.
# Set to empty to turn off. Preview addresses aren't on our own domain, so
# the sign-in cookie never reaches the API from them (#102).
ALLOWED_ORIGIN_REGEX = os.getenv("ALLOWED_ORIGIN_REGEX", r"https://voiceguard-[a-z0-9-]+-voice-guard2\.vercel\.app") or None

# Backups for the pause switches (switches.py): "false" forces one off,
# whatever the database says. Normally the database switch is used.
SIGNUPS_ENABLED = os.getenv("SIGNUPS_ENABLED", "true").strip().lower() != "false"
VOICE_CHECKS_ENABLED = os.getenv("VOICE_CHECKS_ENABLED", "true").strip().lower() != "false"
ENROLLMENT_ENABLED = os.getenv("ENROLLMENT_ENABLED", "true").strip().lower() != "false"

# Security events (audit.py): kept this many days in our database, and also
# sent to PostHog when a project key is set (nothing is sent without one).
AUDIT_RETENTION_DAYS = int(os.getenv("AUDIT_RETENTION_DAYS", "30"))
if AUDIT_RETENTION_DAYS <= 0:
    raise RuntimeError("AUDIT_RETENTION_DAYS must be more than 0.")
POSTHOG_API_KEY = os.getenv("POSTHOG_API_KEY", "").strip()
POSTHOG_HOST = os.getenv("POSTHOG_HOST", "https://us.i.posthog.com").strip()


# Where the client's address comes from, for per-client limits (see
# client_address.py): "cf-connecting-ip" (set by Cloudflare, in front of
# Render), "x-forwarded-for-last" (the entry our last proxy added; only once
# the live check shows it's the client, not a proxy) or "peer" (the direct
# connection; local development). Confirm live after changing.
def client_ip_source(value: str) -> str:
    source = value.strip().lower()
    if source not in ("cf-connecting-ip", "x-forwarded-for-last", "peer"):
        raise RuntimeError("CLIENT_IP_SOURCE must be cf-connecting-ip, x-forwarded-for-last or peer.")
    return source


CLIENT_IP_SOURCE = client_ip_source(os.getenv("CLIENT_IP_SOURCE", "cf-connecting-ip"))


def is_true(value: str) -> bool:
    """Only the word "true" (any case, spaces ignored) turns a switch on."""
    return value.strip().lower() == "true"


# The interactive API docs (/docs, /redoc, /openapi.json). Handy locally,
# but in production they'd hand anyone a map of every route, so off unless
# set to true.
DOCS_ENABLED = is_true(os.getenv("DOCS_ENABLED", ""))

JWT_SECRET = os.getenv("JWT_SECRET", "")
# The sign-in cookie (session_cookie.py). Secure (HTTPS only) unless set to
# false, which local development in Safari needs: Chrome and Firefox accept
# Secure cookies from http://localhost.
SESSION_COOKIE_NAME = "voiceguard_session"
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "true").strip().lower() != "false"
# While the frontend still stores the token itself, it's returned in the
# response body as well as the cookie. Set to false once the frontend uses the
# cookie only: then no page script ever sees the token (#102).
TOKEN_IN_RESPONSE_BODY = os.getenv("TOKEN_IN_RESPONSE_BODY", "true").strip().lower() != "false"
JWT_ALGORITHM = "HS256"
# Who issues our tokens and who they're for: a token minted for anything
# else (or before these were added) is refused.
JWT_ISSUER = "voiceguard-api"
JWT_AUDIENCE = "voiceguard-app"
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "60"))
if JWT_EXPIRE_MINUTES <= 0:
    raise RuntimeError("JWT_EXPIRE_MINUTES must be more than 0.")
# A voice-verified token (password and an approved voice check) is the only
# one that opens the account, so it's kept short.
VERIFIED_TOKEN_MINUTES = int(os.getenv("VERIFIED_TOKEN_MINUTES", "15"))
if VERIFIED_TOKEN_MINUTES <= 0:
    raise RuntimeError("VERIFIED_TOKEN_MINUTES must be more than 0.")

# Sign-in lockout: this many wrong passwords for one email from one client
# within the window locks that client out of that email for the lockout
# time. Other clients (e.g. the account's owner) can still sign in.
LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
# The ceiling: this many wrong passwords for one email from all clients
# together locks the email for everyone, so guessing spread across many
# addresses still stops.
LOGIN_ACCOUNT_MAX_FAILURES = int(os.getenv("LOGIN_ACCOUNT_MAX_FAILURES", "20"))
LOGIN_FAILURE_WINDOW_SECONDS = int(os.getenv("LOGIN_FAILURE_WINDOW_SECONDS", "900"))
LOGIN_LOCKOUT_SECONDS = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "1800"))
if LOGIN_ACCOUNT_MAX_FAILURES < LOGIN_MAX_FAILURES:
    raise RuntimeError("LOGIN_ACCOUNT_MAX_FAILURES must be at least LOGIN_MAX_FAILURES.")
if LOGIN_MAX_FAILURES <= 0 or LOGIN_FAILURE_WINDOW_SECONDS <= 0 or LOGIN_LOCKOUT_SECONDS <= 0:
    raise RuntimeError("LOGIN_MAX_FAILURES, LOGIN_FAILURE_WINDOW_SECONDS and LOGIN_LOCKOUT_SECONDS must be more than 0.")

CHALLENGE_TTL_SECONDS = int(os.getenv("CHALLENGE_TTL_SECONDS", "120"))
if CHALLENGE_TTL_SECONDS <= 0:
    raise RuntimeError("CHALLENGE_TTL_SECONDS must be more than 0.")

# Hosted speech-to-text. Left blank, voice checks answer "unavailable"
# instead of crashing.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "whisper-1")

# Content check limits. Provisional: tune them with real recordings.
# How many passage words may be misheard or missing and still pass.
CONTENT_MAX_MISSED_WORDS = int(os.getenv("CONTENT_MAX_MISSED_WORDS", "1"))
# How many words that aren't in the passage ("um, okay") may be heard and
# still pass. Beyond this, a long recording that happens to contain the
# passage fails.
CONTENT_MAX_EXTRA_WORDS = int(os.getenv("CONTENT_MAX_EXTRA_WORDS", "4"))
if CONTENT_MAX_MISSED_WORDS < 0 or CONTENT_MAX_EXTRA_WORDS < 0:
    raise RuntimeError("CONTENT_MAX_MISSED_WORDS and CONTENT_MAX_EXTRA_WORDS can't be negative.")

# Identity check. The model service turns a recording into a voice
# embedding (see model-service/). Left blank, users with a voiceprint get
# "unavailable"; users without one are unaffected.
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "")
EMBEDDING_SERVICE_TOKEN = os.getenv("EMBEDDING_SERVICE_TOKEN", "")
# Optional Hugging Face access token. The model service runs on ZeroGPU,
# which rations GPU time per caller; with this set, the backend's calls
# count against that account instead of as anonymous use. Without it (or
# once the quota is used up) the service falls back to its CPU.
EMBEDDING_SERVICE_HF_TOKEN = os.getenv("EMBEDDING_SERVICE_HF_TOKEN", "")
# Email (email_sender.py), through Resend's HTTP API: Render's free plan
# blocks SMTP. EMAIL_FROM is e.g. "VoiceGuard <noreply@send.example.com>" on
# a domain verified in Resend; until there is one, only
# "onboarding@resend.dev", which Resend delivers only to the Resend
# account's own address. Left blank, sending answers 503; nothing else is
# affected.
EMAIL_API_KEY = os.getenv("EMAIL_API_KEY", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "")

# Password reset by email (password_reset.py, #109). The emailed link opens
# this page of the frontend, with the token after a "#".
PASSWORD_RESET_URL = os.getenv("PASSWORD_RESET_URL", "https://app.get-voiceguard.tech/reset-password").rstrip("/")
# How long a reset link works.
PASSWORD_RESET_MINUTES = int(os.getenv("PASSWORD_RESET_MINUTES", "30"))
# Reset requests per email address per RATE_LIMIT_WINDOW_SECONDS, counted
# whether or not the address has an account (so the limit gives nothing
# away), and from everyone together. Each reset email comes out of our
# Resend allowance (100 a day on the free plan).
PASSWORD_RESET_EMAIL_LIMIT = int(os.getenv("PASSWORD_RESET_EMAIL_LIMIT", "3"))
PASSWORD_RESET_RATE_LIMIT = int(os.getenv("PASSWORD_RESET_RATE_LIMIT", "30"))
if PASSWORD_RESET_MINUTES <= 0 or PASSWORD_RESET_EMAIL_LIMIT <= 0 or PASSWORD_RESET_RATE_LIMIT <= 0:
    raise RuntimeError("PASSWORD_RESET_MINUTES, PASSWORD_RESET_EMAIL_LIMIT and PASSWORD_RESET_RATE_LIMIT must be more than 0.")
# Email verification at signup (email_verification.py, #110). Off by default:
# turn it on only once the frontend has its "check your email" screen and
# EMAIL_FROM is on a domain verified in Resend (otherwise real users never
# get the code). While off, new accounts are made as before. Turning it off
# again doesn't unlock accounts already waiting for a code.
EMAIL_VERIFICATION_REQUIRED = os.getenv("EMAIL_VERIFICATION_REQUIRED", "false").strip().lower() in ("1", "true", "yes")
# How long a code works, and how many wrong tries use it up.
EMAIL_CODE_MINUTES = int(os.getenv("EMAIL_CODE_MINUTES", "15"))
EMAIL_CODE_MAX_TRIES = int(os.getenv("EMAIL_CODE_MAX_TRIES", "5"))
# Emails per address per RATE_LIMIT_WINDOW_SECONDS: codes, the one sent at
# signup included, and "you already have an account" notices (#111). Counted
# for every address, account or not. Each is from our Resend allowance.
EMAIL_CODE_SEND_LIMIT = int(os.getenv("EMAIL_CODE_SEND_LIMIT", "5"))
# Confirmation tries and new-code requests per client per window (#111):
# both work by address, without a sign-in.
EMAIL_CODE_CLIENT_LIMIT = int(os.getenv("EMAIL_CODE_CLIENT_LIMIT", "30"))
# An account never confirmed is deleted this long after signup, so it can't
# hold on to someone else's address.
UNVERIFIED_ACCOUNT_HOURS = int(os.getenv("UNVERIFIED_ACCOUNT_HOURS", "24"))
if EMAIL_CODE_MINUTES <= 0 or EMAIL_CODE_MAX_TRIES <= 0 or EMAIL_CODE_SEND_LIMIT <= 0 or UNVERIFIED_ACCOUNT_HOURS <= 0:
    raise RuntimeError(
        "EMAIL_CODE_MINUTES, EMAIL_CODE_MAX_TRIES, EMAIL_CODE_SEND_LIMIT and UNVERIFIED_ACCOUNT_HOURS must be more than 0."
    )
# Which model made the voiceprints. Changing models means re-enrolling.
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "speechbrain/spkrec-ecapa-voxceleb")
# Encrypts voiceprints at rest. A Fernet key: generate one with
# python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
VOICEPRINT_KEY = os.getenv("VOICEPRINT_KEY", "")
# Lowest cosine similarity that counts as the same speaker. Provisional:
# SpeechBrain's own default (0.25) let two different synthetic voices pass
# as each other on six-word clips (they scored 0.33 and 0.42; the same
# voice scored 0.80 to 0.87). Set it from the evaluation harness with real
# recordings before relying on it.
IDENTITY_THRESHOLD = float(os.getenv("IDENTITY_THRESHOLD", "0.5"))
if not -1.0 <= IDENTITY_THRESHOLD <= 1.0:
    raise RuntimeError("IDENTITY_THRESHOLD must be between -1 and 1.")
# Liveness check, run by the same model service. Lowest liveness score that
# counts as a live person; recordings below it are rejected even when the
# voice matches. The score is the model's raw "real" output, not a
# probability, so each model has its own, looked up by the name the service
# reports with every score: switching or rolling back the model needs no
# backend change, whichever goes first. A model with no threshold here
# fails every liveness check (liveness_check.py), so add a new model's
# threshold before the service runs it. Chosen on the team's recordings
# (ml/liveness/README.md):
# - aasist-xlsr-tune (#231): on the two speakers it was chosen on, 2 of 20
#   live reads rejected and 0 of 6 replays passing; on the other two, 1 of
#   20 and 1 of 6.
# - aasist-xlsr: 3 of 20 and 0 of 6; 1 of 20 and 1 of 6.
# - aasist-first-try: can't tell replays from live reads (EER 50%).
# LIVENESS_THRESHOLDS replaces some of them without a release, e.g.
# "aasist-xlsr-tune=1.3"; each value only ever applies to its own model.
DEFAULT_LIVENESS_THRESHOLDS = {"aasist-xlsr-tune": 1.2, "aasist-xlsr": 1.7, "aasist-first-try": 0.5}


def liveness_thresholds(setting: str, old_setting: str = "") -> dict[str, float]:
    """The defaults with LIVENESS_THRESHOLDS ("model=number,...") applied."""
    if old_setting:
        # One number for whatever model runs is what made rollout order matter.
        raise RuntimeError(
            "LIVENESS_THRESHOLD was replaced by LIVENESS_THRESHOLDS, one per model (e.g. 'aasist-xlsr-tune=1.2'); "
            "remove it."
        )
    thresholds = dict(DEFAULT_LIVENESS_THRESHOLDS)
    for item in filter(None, (part.strip() for part in setting.split(","))):
        name, equals, value = (piece.strip() for piece in item.partition("="))
        try:
            threshold = float(value)
        except ValueError:
            threshold = math.nan
        if not name or not equals or not math.isfinite(threshold):
            raise RuntimeError("LIVENESS_THRESHOLDS must look like 'model=number,model=number'.")
        thresholds[name] = threshold
    return thresholds


LIVENESS_THRESHOLDS = liveness_thresholds(os.getenv("LIVENESS_THRESHOLDS", ""), os.getenv("LIVENESS_THRESHOLD", ""))

# Whether a voice check's answer says which check (words, voice, liveness)
# passed or failed (#112). Off by default: knowing which check failed helps
# someone tune a replay or voice clone. Off, the answer has only the outcome,
# a general reason and the attempts left; the server log keeps the details.
# Set to true only for demos or debugging, never on the live server.
VERIFY_CHECK_DETAILS = os.getenv("VERIFY_CHECK_DETAILS", "false").strip().lower() in ("1", "true", "yes")

# Failed voice checks. After this many rejections within the window, voice
# checks are locked for the lockout time, and the user can record a new
# Voice ID with an emailed code (#20, recovery.py). Only rejections count,
# not outages or unenrolled users.
VOICE_MAX_FAILURES = int(os.getenv("VOICE_MAX_FAILURES", "3"))
VOICE_FAILURE_WINDOW_SECONDS = int(os.getenv("VOICE_FAILURE_WINDOW_SECONDS", "1800"))
VOICE_LOCKOUT_SECONDS = int(os.getenv("VOICE_LOCKOUT_SECONDS", "1800"))
if VOICE_MAX_FAILURES <= 0 or VOICE_FAILURE_WINDOW_SECONDS <= 0 or VOICE_LOCKOUT_SECONDS <= 0:
    raise RuntimeError("VOICE_MAX_FAILURES, VOICE_FAILURE_WINDOW_SECONDS and VOICE_LOCKOUT_SECONDS must be more than 0.")

# Per-user limits. Each voice check is a paid speech-to-text call, so these
# cap what one account can spend. After 3 failed voice attempts checks
# pause (and a new Voice ID can be recorded, #20), so a real user stays
# well under them.
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "3600"))
CHALLENGE_RATE_LIMIT = int(os.getenv("CHALLENGE_RATE_LIMIT", "20"))
VERIFY_RATE_LIMIT = int(os.getenv("VERIFY_RATE_LIMIT", "10"))
# Voice checks per account per day (UTC), so one account can't use most of
# the shared TRANSCRIPTION_DAILY_BUDGET: at 10 an hour it could otherwise make
# 240 a day. With 30, spending the whole budget takes 10+ accounts, which the
# per-client signup limit slows down.
VERIFY_DAILY_LIMIT = int(os.getenv("VERIFY_DAILY_LIMIT", "30"))
if VERIFY_DAILY_LIMIT <= 0:
    raise RuntimeError("VERIFY_DAILY_LIMIT must be more than 0.")
# New accounts per window from everyone together: a backstop well above
# normal use, in case client addresses turn out to be fakeable. Each account
# gets its own voice-check allowance above, so without a cap one person could
# open many accounts to multiply the paid calls.
SIGNUP_RATE_LIMIT = int(os.getenv("SIGNUP_RATE_LIMIT", "100"))
# Paid speech-to-text calls per day (UTC) from everyone together, voice
# checks and enrollment samples alike. Once spent, both answer 503 "try
# later" until midnight UTC, so a flood of requests can't drain the prepaid
# credit.
TRANSCRIPTION_DAILY_BUDGET = int(os.getenv("TRANSCRIPTION_DAILY_BUDGET", "300"))
if TRANSCRIPTION_DAILY_BUDGET <= 0:
    raise RuntimeError("TRANSCRIPTION_DAILY_BUDGET must be more than 0.")

# Per-client limits (one address, see client_address.py), same window. They
# stop one sender without affecting anyone else, alongside the per-account
# limits above. A household or office shares one address, so they're set
# well above one person's use.
SIGNUP_CLIENT_LIMIT = int(os.getenv("SIGNUP_CLIENT_LIMIT", "5"))
LOGIN_CLIENT_LIMIT = int(os.getenv("LOGIN_CLIENT_LIMIT", "30"))
CHALLENGE_CLIENT_LIMIT = int(os.getenv("CHALLENGE_CLIENT_LIMIT", "60"))
VERIFY_CLIENT_LIMIT = int(os.getenv("VERIFY_CLIENT_LIMIT", "30"))
ENROLL_CLIENT_LIMIT = int(os.getenv("ENROLL_CLIENT_LIMIT", "60"))
if (
    min(
        SIGNUP_CLIENT_LIMIT,
        LOGIN_CLIENT_LIMIT,
        CHALLENGE_CLIENT_LIMIT,
        VERIFY_CLIENT_LIMIT,
        ENROLL_CLIENT_LIMIT,
        EMAIL_CODE_CLIENT_LIMIT,
    )
    <= 0
):
    raise RuntimeError("The *_CLIENT_LIMIT settings must be more than 0.")
if RATE_LIMIT_WINDOW_SECONDS <= 0 or CHALLENGE_RATE_LIMIT <= 0 or VERIFY_RATE_LIMIT <= 0 or SIGNUP_RATE_LIMIT <= 0:
    raise RuntimeError(
        "RATE_LIMIT_WINDOW_SECONDS, CHALLENGE_RATE_LIMIT, VERIFY_RATE_LIMIT and SIGNUP_RATE_LIMIT must be more than 0."
    )

# Enrollment. Provisional limits: set them from the evaluation harness and
# the per-sample log lines once there are real recordings.
# How many good samples make a voiceprint.
ENROLL_SAMPLES_REQUIRED = int(os.getenv("ENROLL_SAMPLES_REQUIRED", "3"))
# Least voice (not silence) a sample must hold. Only 30 ms slices above
# about -40 dBFS count, so pauses and quiet sounds don't: 300 Common Voice
# read sentences (about 4 s each) gave a median of 2.1 s, and a quarter
# under 1.4 s. Raising this would turn away many genuine reads; the words
# are what show the whole sentence was read.
ENROLL_MIN_SPEECH_SECONDS = float(os.getenv("ENROLL_MIN_SPEECH_SECONDS", "1.5"))
# Most of a sample that may be cut off at full volume (0.01 = 1%).
ENROLL_MAX_CLIPPED_SHARE = float(os.getenv("ENROLL_MAX_CLIPPED_SHARE", "0.01"))
# Lowest similarity between a new sample and each of the user's earlier
# ones (every one, not just their average). Below it, the sample is
# probably noise, another voice, or a bad microphone. Set above
# IDENTITY_THRESHOLD: samples recorded minutes apart in one place should
# be closer to each other than a later voice check is to the voiceprint.
ENROLL_CONSISTENCY_THRESHOLD = float(os.getenv("ENROLL_CONSISTENCY_THRESHOLD", "0.6"))
# Words heard beyond the sentence that a sample may still have (a stumble,
# a repeated word). Every word of the sentence must be there regardless.
ENROLL_MAX_EXTRA_WORDS = int(os.getenv("ENROLL_MAX_EXTRA_WORDS", "2"))
# Sentences handed out for enrollment are remembered so a sample can be
# checked against them. Only each user's newest few are kept, since the
# screen can ask for a new one at any time.
ENROLL_PROMPTS_KEPT = int(os.getenv("ENROLL_PROMPTS_KEPT", "5"))
# How long accepted samples wait for the rest before they're thrown away.
ENROLL_SESSION_TTL_SECONDS = int(os.getenv("ENROLL_SESSION_TTL_SECONDS", "1800"))
# Each sample is a model-service call. A user who has to redo every take
# still stays well under this.
ENROLL_RATE_LIMIT = int(os.getenv("ENROLL_RATE_LIMIT", "20"))
# Enrollment only in the signup session: with the signup token, this long
# after the account was created (see enrollment_window.py).
ENROLL_WINDOW_MINUTES = int(os.getenv("ENROLL_WINDOW_MINUTES", "30"))
if ENROLL_WINDOW_MINUTES <= 0:
    raise RuntimeError("ENROLL_WINDOW_MINUTES must be more than 0.")


def grace_until(value: str):
    """The one-off grace period's end (ISO 8601, UTC if no zone given), or
    None when empty (no grace period)."""
    value = value.strip()
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


# Accounts created before this moment that never enrolled may enroll after
# signing in, until it. Default: the start of the security test week
# (Monday 2026-11-16 00:00 US Eastern).
ENROLL_GRACE_UNTIL = grace_until(os.getenv("ENROLL_GRACE_UNTIL", "2026-11-16T05:00:00Z"))
if ENROLL_SAMPLES_REQUIRED <= 0 or ENROLL_SESSION_TTL_SECONDS <= 0 or ENROLL_RATE_LIMIT <= 0:
    raise RuntimeError("ENROLL_SAMPLES_REQUIRED, ENROLL_SESSION_TTL_SECONDS and ENROLL_RATE_LIMIT must be more than 0.")
if ENROLL_MIN_SPEECH_SECONDS < 0 or not 0.0 <= ENROLL_MAX_CLIPPED_SHARE <= 1.0:
    raise RuntimeError("ENROLL_MIN_SPEECH_SECONDS can't be negative; ENROLL_MAX_CLIPPED_SHARE must be between 0 and 1.")
if not -1.0 <= ENROLL_CONSISTENCY_THRESHOLD <= 1.0:
    raise RuntimeError("ENROLL_CONSISTENCY_THRESHOLD must be between -1 and 1.")
if ENROLL_MAX_EXTRA_WORDS < 0 or ENROLL_PROMPTS_KEPT <= 0:
    raise RuntimeError("ENROLL_MAX_EXTRA_WORDS can't be negative; ENROLL_PROMPTS_KEPT must be more than 0.")
