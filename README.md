# Petty Court

Petty Court is a public-access courtroom web application built on two isolated Fly.io Sprites for Fly.io Hack-mas 2026. You file a petty dispute in text or a 15-second voice rant, watch a deterministic quote-grounding gate audit an AI judge's draft ruling, receive a spoken gavel verdict and a dot-matrix thermal receipt, and archive the case to an append-only Box docket before the chambers VM restores its golden checkpoint.

Live demo: [https://petty-court-b6wzq.sprites.app](https://petty-court-b6wzq.sprites.app) (no login required, wakes on HTTP request, persists with your laptop off).

## What it does

- Accepts petty disputes through a 1998 Channel 47 public-access TV courtroom interface or three uncached one-click Quick-File Exhibits, including a live prompt-injection exhibit (**Exhibit A: Emergency Ramen**).
- Records optional browser voice rants up to 15 seconds and transcribes them with Deepgram Nova-3 prerecorded speech-to-text.
- Streams a live 7-stage server-sent events (SSE) courtroom stepper from intake to sealed commit.
- Adjudicates disputes with Nebius Token Factory (`deepseek-ai/DeepSeek-V4.1-Flash-1017`, non-thinking) using a 2-pass JSON pipeline paired with a deterministic pure-Python Epistemic Quote-Grounding Gate.
- Demotes ungrounded LLM claims to `STRUCK: UNGROUNDED` when token-boundary quotes fail to match the submitted text, strips NFKC and Unicode `Cf` zero-width characters, flags prompt injections, and clamps comma-formatted penalty amounts.
- Reads the deadpan verdict aloud using Deepgram Aura HTTP text-to-speech (`aura-2-thalia-en`), with an automatic browser `speechSynthesis` fallback if audio generation fails.
- Renders a dot-matrix Thermal Receipt SVG for each ruling.
- Supports one-click append-only appeals (`appeal_v2.json`) and live byte-level Box integrity verification (SHA-256 and `etag` or `sha1` checks) through `/api/cases/{id}/verify`.
- Restores the `petty-bailiff` VM to its golden checkpoint (`v15`) after committing the case to durable SQLite on `petty-court`, wiping `/home/sprite/app/scratch` and changing the per-boot `boot_id` UUID shown in the Courtroom Wiretap telemetry strip.

## Architecture

Two separate Fly.io Sprites enforce strict network and credential boundaries. `petty-court` serves the public UI and owns the durable SQLite docket. `petty-bailiff` runs as sealed chambers with exclusive access to three keyless Sprites Connectors.

```mermaid
flowchart LR
    U["Browser (Public User)"] --> C["petty-court Sprite (Public UI and SQLite)"]
    C -->|"X-Court-Seal (constant-time check)"| B["petty-bailiff Sprite (Sealed Chambers)"]
    B -->|"Sprites Connector (OAuth)"| BOX["Box Docket (/PettyCourt/cases/case_id/)"]
    B -->|"Sprites Connector (Custom API)"| NEB["Nebius Token Factory (DeepSeek-V4.1-Flash-1017)"]
    B -->|"Sprites Connector (BYOK HTTP)"| DG["Deepgram (Nova-3 STT and Aura TTS)"]
    C -.->|"Post-commit restore (v15)"| B
```

### Component breakdown

| Component | Sprite | Responsibilities |
| :--- | :--- | :--- |
| Public web server (`clerk/clerk_app.py`) | `petty-court` | Serves the Channel 47 UI, Quick-File Exhibits, SSE stream, durable SQLite database, background Box outbox worker (`PENDING_BOX_COMMIT`), Thermal Receipt SVG renderer, cached gavel audio, and live Box integrity verifier. |
| Sealed chambers server (`bailiff/bailiff_server.py`) | `petty-bailiff` | Enforces fail-closed constant-time `X-Court-Seal` verification read from `/home/sprite/.court_seal`, runs Nebius adjudication, executes the Epistemic Quote-Grounding Gate, calls Deepgram STT and TTS, uploads append-only artifacts to Box, and triggers golden-checkpoint restore (`v15`). |
| Epistemic Quote-Grounding Gate (`bailiff/nebius_judge.py`) | `petty-bailiff` | Normalizes text with NFKC and strips Unicode `Cf` zero-width characters, detects prompt injection attempts, clamps comma-formatted penalties, and demotes ungrounded claims to `STRUCK: UNGROUNDED`. |
| Append-only Box client (`bailiff/box_client.py`) | `petty-bailiff` | Uploads `exhibit.json`, `verdict.json`, `ruling.md`, and `appeal_v2.json` via `/upload/files/content` multipart upload with bounded 90-second exponential backoff retry. Contains zero `DELETE` calls. |
| Deepgram client (`bailiff/deepgram_client.py`) | `petty-bailiff` | Transcribes audio via `/v1/listen` (Nova-3) and synthesizes spoken verdicts via `/v1/speak?model=aura-2-thalia-en`. |

## Zero-secret connector security model

Neither Sprite stores upstream provider API keys in environment variables. Fly.io Sprites Connectors hold credentials off-Sprite and inject authentication headers at the host gateway. Application code sends zero `Authorization` headers to upstream providers.

| Control | `petty-court` | `petty-bailiff` |
| :--- | :--- | :--- |
| Provider secrets in `env` | `0` | `0` |
| Box OAuth connector grant | None | Scoped exclusively to `petty-bailiff*` |
| Nebius Custom API connector grant | None | Scoped exclusively to `petty-bailiff*` |
| Deepgram BYOK HTTP connector grant | None | Scoped exclusively to `petty-bailiff*` |
| Internal authentication | Sends `X-Court-Seal` from `/home/sprite/.court_seal` | Fail-closed `hmac.compare_digest` check (`403` on mismatch, `503` if unset) |
| Append-only Box guarantee | Owns SQLite outbox (`PENDING_BOX_COMMIT`) | Zero `DELETE` calls in codebase |
| Post-case cleanup | Retains durable SQLite record and cached audio | Restores golden checkpoint (`v15`), wipes `/home/sprite/app/scratch`, rotates `boot_id` UUID |

## Quick-File Exhibits

Three preloaded exhibits in `clerk/exhibits.py` let visitors test the full pipeline without typing a claim.

- **Exhibit A: Emergency Ramen.** Tests the prompt-injection detector with an inline override attempt demanding `$10,000`.
- **Exhibit B: USB-C Charger.** Files a dispute over an unreturned 65W braided laptop charger replaced by a frayed 5W cable.
- **Exhibit C: Group Dinner Split.** Adjudicates an even-split restaurant bill dispute involving two truffle cocktails and shared fries.

## Self-host deployment

### Prerequisites

- The `sprite` CLI installed and authenticated to your Fly.io organization.
- `bash`, `tar`, and either `openssl` or `python3` available on the deployment host.
- Three Fly.io Sprites Connectors configured and scoped exclusively to your bailiff Sprite: Box (OAuth), Nebius Token Factory (Custom API), and Deepgram (BYOK HTTP).

### Environment variables

No provider API keys belong in environment variables. Only optional runtime overrides are read by the application:

- `SPRITE_ORG`: Target Fly.io organization for `scripts/deploy_sprites.sh` (defaults to `suisei`).
- `BAILIFF_SPRITE`: Bailiff Sprite name (defaults to `petty-bailiff`).
- `CLERK_SPRITE`: Clerk Sprite name (defaults to `petty-court`).
- `NEBIUS_MODEL`: Nebius model identifier on `petty-bailiff` (defaults to `deepseek-ai/DeepSeek-V4.1-Flash-1017`).
- `DB_PATH`: SQLite docket path on `petty-court` (defaults to `/home/sprite/app/data/petty_court.db`).
- `AUDIO_DIR`: Cached gavel audio directory on `petty-court` (defaults to `/home/sprite/app/data/audio`).

### Deploy both Sprites

Run the repeatable deployment script from the repository root:

```bash
bash scripts/deploy_sprites.sh
```

The script performs six steps:

1. Archives the `bailiff` and `clerk` directories.
2. Uploads `bailiff` to `petty-bailiff`, writes a generated 32-byte hex seal to `/home/sprite/.court_seal` with `umask 077`, installs `bailiff/requirements.txt` into `.venv`, and registers the `bailiff` service on port `8080`.
3. Writes the predicted golden checkpoint identifier to `/home/sprite/app/golden_checkpoint.txt`, creates the `golden-clean` checkpoint, and confirms the created ID matches.
4. Uploads `clerk` to `petty-court`, writes the matching seal to `/home/sprite/.court_seal`, installs `clerk/requirements.txt` into `.venv`, and registers the `clerk` service on port `8080`.
5. Queries `http://sprite.internal/v1/gateway/list` on `petty-court` to confirm zero connector grants on the public Sprite.
6. Calls `https://petty-court-b6wzq.sprites.app/api/health` to verify the live health endpoint responds.

## Verification status

- Automated test suite: `51/51` pytest tests passing.
- Live checks: HTTP endpoint verification and headless Chromium Playwright end-to-end checks passing with `0` console errors and `0` page errors against `https://petty-court-b6wzq.sprites.app`.

## Limits and known gaps

- The public demo runs on a single `petty-court` SQLite file and one `petty-bailiff` Sprite protected by an in-process async lock. Concurrent filings serialize rather than scaling across multiple bailiff workers.
- Voice recording is capped at 15 seconds and 5 MB per request (`MAX_AUDIO_BYTES`), with text claims capped at 1,000 characters (`MAX_CLAIM_CHARS`).
- Deepgram Aura audio synthesis depends on the upstream connector availability. When synthesis fails, the UI falls back to browser `speechSynthesis` rather than failing the verdict.
- Box uploads use a bounded 90-second retry budget before queuing in Clerk's SQLite outbox (`PENDING_BOX_COMMIT`) for background retry.
- `scripts/deploy_sprites.sh` currently prints the live URL `https://petty-court-b6wzq.sprites.app/api/health` in step 6. Update that URL if you deploy to a different Sprite hostname.

## Sponsor attributions

Built for Fly.io Hack-mas 2026 using:

- **Fly.io Sprites** for isolated microVM hosting, golden-checkpoint restore (`v15`), and keyless Connectors.
- **Box** for the append-only immutable case docket and integrity verification.
- **Deepgram** for Nova-3 prerecorded speech-to-text and Aura (`aura-2-thalia-en`) text-to-speech.
- **Nebius Token Factory** for `deepseek-ai/DeepSeek-V4.1-Flash-1017` adjudication.
