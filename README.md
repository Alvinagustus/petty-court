# Petty Court

Petty Court turns minor disagreements into formal small-claims courtroom rulings. Submit a dispute by text or a 15-second voice rant, watch the court check every quote against your words, hear the verdict read aloud, and download a dot-matrix thermal receipt. Every case is saved to an append-only Box archive, and the private judge VM resets to a clean checkpoint after each ruling, even if you close the tab early.

Built for Fly.io Hack-mas 2026 on **Fly.io Sprites**, **Box**, and **Deepgram**.

- Live demo: [https://petty-court-b6wzq.sprites.app](https://petty-court-b6wzq.sprites.app) (no login required, wakes on HTTP request)
- Demo video: [Watch on X](https://x.com/AlvinAgustus/status/2138481831444197526)

![Petty Court live interface showing dispute filing, verdict grounding, thermal receipt, courtroom wiretap, and public docket](docs/screenshots/petty-court-live.png)

## What it does

- Accepts claims through a zero-login courtroom web interface or three one-click quick exhibits, including a prompt-injection test (**Roommate Ate My Emergency Ramen**).
- Records voice rants for up to 15 seconds in the browser and transcribes them with **Deepgram Nova-3**. A recording is enough to file a case on its own. Typing both sides is optional.
- Streams live courtroom progress from intake to final filing over server-sent events.
- Extracts claims with supporting quotes, then checks each quote against the submitted text in plain Python before the judge rules. A quote must match word for word, ignoring case and punctuation. Quotes that do not appear, are shorter than three words, or drop a nearby negation or denial ("did not eat" quoted as "eat") are marked `STRUCK: UNGROUNDED`. The judge receives only the quotes that pass. The same step flags common prompt-injection phrasing, and a flagged case cannot carry a penalty of 1,000 or more in any currency.
- Reads the verdict aloud with **Deepgram Aura** (`aura-2-thalia-en`), falling back to browser speech synthesis if audio generation fails.
- Renders a dot-matrix Thermal Receipt SVG for each ruling.
- Archives every case to an append-only **Box** folder (`exhibit.json`, `verdict.json`, `ruling.md`, and the original voice recording if there is one). You can file an append-only appeal (`appeal_v2.json`), which is weighed against both original statements and becomes the ruling shown for the case, and check every file in the case against Box through `/api/cases/{id}/verify`.
- Resets the private chambers VM to its clean golden checkpoint after each case commits, clearing temporary files and rotating its boot ID.

## How the two Sprites work

Petty Court splits the app across two isolated **Fly.io Sprites** so public traffic never shares a machine or credential boundary with external services.

```mermaid
flowchart LR
    U["Browser"] --> C["petty-court (Public UI and SQLite)"]
    C -->|"X-Court-Seal"| B["petty-bailiff (Private Chambers)"]
    B -->|"Sprites Connector"| BOX["Box (Append-Only Docket)"]
    B -->|"Sprites Connector"| DG["Deepgram (Nova-3 and Aura)"]
    B -->|"Sprites Connector"| LLM["Configured Judge Model"]
    C -.->|"Reset to golden checkpoint"| B
```

- `petty-court` serves the public web UI, stores the local SQLite docket, caches verdict audio, and tracks pending Box uploads. It holds `0` provider secrets and `0` Sprites Connector grants.
- `petty-bailiff` runs as private chambers. Its URL is reachable, but every request needs a shared `X-Court-Seal` header (checked with `hmac.compare_digest` from `/home/sprite/.court_seal`). It is the only Sprite granted access to the keyless Sprites Connectors.

## Why Sprites Connectors, Box, and Deepgram matter

- **Fly.io Sprites Connectors.** Neither Sprite stores API keys in environment variables. Connectors inject credentials at the host gateway, scoped exclusively to `petty-bailiff`. Application code never sends upstream `Authorization` headers.
- **Golden-checkpoint reset.** After a case commits to SQLite on `petty-court`, `petty-bailiff` restores its golden checkpoint. This takes about 4 to 10 seconds, wipes `/home/sprite/app/scratch` and rotates the `boot_id` UUID so the next case starts from a clean disk.
- **Box append-only archive.** `bailiff/box_client.py` contains `0` delete calls. The app never deletes or overwrites a case file. `/api/cases/{id}/verify` downloads every file in the case from Box, including appeals and the voice recording, and compares each SHA-256 hash with the one stored on `petty-court`.
- **Deepgram voice pipeline.** Nova-3 transcribes spoken rants directly into text claims, and Aura turns the final written verdict into deadpan spoken audio.

| Control | `petty-court` | `petty-bailiff` |
| :--- | :--- | :--- |
| Provider secrets in environment | `0` | `0` |
| Box, Deepgram, and Custom API connector grants | None | Scoped exclusively to `petty-bailiff` |
| Internal auth | Sends `X-Court-Seal` | Rejects missing or wrong seal (`403` or `503`) |
| Post-ruling state | Keeps durable SQLite record | Restores golden checkpoint and wipes scratch disk |

## Code layout

- `clerk/clerk_app.py`: Public web server, SSE stream, SQLite docket, background Box retry queue (`PENDING_BOX_COMMIT`), Thermal Receipt SVG renderer, and Box integrity verifier.
- `clerk/background.py`: Finishes each filing and the reset after a browser disconnect, holding the Sprite awake with the Tasks API.
- `clerk/chambers_gate.py`: Makes Box checks wait for a chambers reset, and the reset wait for running checks.
- `clerk/exhibits.py`: Three preloaded Quick-File Exhibits (**Exhibit A: Emergency Ramen**, **Exhibit B: USB-C Charger**, and **Exhibit C: Group Dinner Split**).
- `bailiff/bailiff_server.py`: Private chambers server enforcing `X-Court-Seal`, coordinating adjudication, running voice calls, uploading to Box, and triggering the checkpoint restore.
- `bailiff/nebius_judge.py`: Two-pass JSON judge pipeline and deterministic quote-grounding check (strips hidden Unicode characters, flags prompt injections, limits damages on flagged cases, and demotes unsupported quotes).
- `bailiff/box_client.py`: Append-only multipart uploader for Box with bounded 90-second retries.
- `bailiff/deepgram_client.py`: Deepgram `/v1/listen` (Nova-3) and `/v1/speak` (Aura) client.

## Run and deploy

### Prerequisites

- The `sprite` CLI installed and logged into your Fly.io organization.
- `bash`, `tar`, and either `openssl` or `python3`.
- Three keyless Sprites Connectors scoped exclusively to your bailiff Sprite: **Box** (OAuth), **Deepgram** (BYOK HTTP), and a custom model API connector.

### Optional environment variables

Leave all provider API keys out of environment variables. Only these runtime overrides are used:

- `SPRITE_ORG`: Fly.io organization for `scripts/deploy_sprites.sh` (default: `suisei`).
- `BAILIFF_SPRITE`: Private chambers Sprite name (default: `petty-bailiff`).
- `CLERK_SPRITE`: Public web Sprite name (default: `petty-court`).
- `NEBIUS_MODEL`: Model identifier on `petty-bailiff` (default: `deepseek-ai/DeepSeek-V4.1-Flash-1017`).
- `DB_PATH`: SQLite path on `petty-court` (default: `/home/sprite/app/data/petty_court.db`).
- `AUDIO_DIR`: Verdict audio directory on `petty-court` (default: `/home/sprite/app/data/audio`).

### Deploy both Sprites

Run the deployment script from the repository root:

```bash
bash scripts/deploy_sprites.sh
```

The script performs six steps:

1. Packages the `bailiff` and `clerk` directories.
2. Uploads `bailiff` to `petty-bailiff`, writes a generated 32-byte hex seal to `/home/sprite/.court_seal` with `umask 077`, installs Python dependencies into `.venv`, and registers the service on port `8080`.
3. Writes the expected checkpoint ID to `/home/sprite/app/golden_checkpoint.txt`, creates the `golden-clean` checkpoint, and confirms the ID matches.
4. Uploads `clerk` to `petty-court`, writes the matching seal, installs dependencies into `.venv`, and registers the service on port `8080`.
5. Checks `http://sprite.internal/v1/gateway/list` on `petty-court` to confirm `0` connector grants on the public Sprite.
6. Calls `https://petty-court-b6wzq.sprites.app/api/health` to confirm the live deployment responds.

## Verification

- `125/125` pytest tests pass.
- Live HTTP checks and headless Chromium Playwright checks pass against `https://petty-court-b6wzq.sprites.app` with `0` console errors and `0` page errors.
- **Noisy-environment voice rant E2E (`Deepgram Nova-3`)**: Tested live via browser `Record voice` (`MediaRecorder` -> multipart `/api/cases` -> Deepgram Nova-3 `/v1/listen`) using spoken audio mixed with 4-stream overlapping cafe chatter, room rumble, and clatter transients at `8.75 dB` active SNR (`16 kHz` mono WAV). Result: `100%` exact word-for-word transcript match (`0%` WER), original noisy recording playable directly above the transcript (`GET /api/cases/PC-20261231043045-06718F/voice-rant`, `audio/webm`), live Box SHA-256 verification (`2688820831094`, `Verified match`), Deepgram Aura verdict audio, and `Env secrets: 0`.
  - Inspect live verifiable case (expand **Submitted claims and transcript** to play the original noisy cafe recording above the transcript, play the verdict audio, or click **Verify Box record**): [https://petty-court-b6wzq.sprites.app/?case=PC-20261231043045-06718F](https://petty-court-b6wzq.sprites.app/?case=PC-20261231043045-06718F)

![Live noisy-environment voice rant E2E proof showing playable noisy recording above 100% exact Deepgram Nova-3 transcription at 8.75 dB SNR and live Box SHA-256 Verified match](docs/screenshots/voice-rant-noisy-proof.png)

## Limits

- Every filing is public and permanent, including its text, voice recording, and appeals. The app has no way to remove a case, so leave out private details.
- The quote check confirms that a quote exists in the filing. It does not prove the claim is true, and it does not check the one-line summary shown above a quote or the wording of the final ruling.
- Dropped negations and denials are recognised in English and Indonesian only, from a fixed word list. Text in other languages is matched word for word without that check.
- The first seven appeals on the live docket, filed on December 31, 2026, quote the earlier ruling as if the plaintiff had said it. Those records are kept as filed.
- Prompt-injection flags come from a fixed set of patterns, so unusual phrasing can go unflagged. Isolation does not depend on them: the judge model has no tools and never receives credentials.
- The live demo runs on one `petty-court` SQLite database and one `petty-bailiff` Sprite protected by an in-process async lock. Concurrent rulings run one at a time.
- Cases filed before per-file hashes were stored can only check their verdict and appeals, and their voice recordings are not in Box.
- The browser stops recording at 15 seconds. The server limits uploads to 5 MB (`MAX_AUDIO_BYTES`) but does not check their length, and uses the first 1,000 characters of a transcript as the claim. Text claims are capped at 1,000 characters (`MAX_CLAIM_CHARS`).
- Spoken audio depends on Deepgram connector availability. If synthesis fails, the browser falls back to built-in speech synthesis.
- If Box does not accept a live filing within about 15 seconds, the case is queued in SQLite (`PENDING_BOX_COMMIT`) and retried in the background up to 10 times. After that it is marked `FAILED` and stays only in SQLite.
- If a checkpoint reset fails, the page shows it, but the court still hears the next case.
- Step 6 of `scripts/deploy_sprites.sh` checks the hardcoded URL `https://petty-court-b6wzq.sprites.app/api/health`. Update that line when deploying to a different hostname.

## Sponsors and credits

Built for Fly.io Hack-mas 2026 using:

- **Fly.io Sprites** for isolated microVMs, golden-checkpoint reset, and keyless Connectors.
- **Box** for append-only case storage and live integrity verification.
- **Deepgram** for Nova-3 speech-to-text and Aura text-to-speech.

Technical note: The default judge model configuration uses **Nebius Token Factory** (`deepseek-ai/DeepSeek-V4.1-Flash-1017`, non-thinking mode) via the custom API Sprites Connector on `petty-bailiff`.
