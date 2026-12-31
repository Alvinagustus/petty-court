#!/usr/bin/env bash
# Repeatable deployment script for PETTY COURT on Fly.io Sprites 1 (org: suisei / personal).
# Requires `sprite` CLI authenticated locally or on the deployment host.
# Never stores provider API keys in environment variables on either Sprite.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ORG="${SPRITE_ORG:-suisei}"
BAILIFF_SPRITE="${BAILIFF_SPRITE:-petty-bailiff}"
CLERK_SPRITE="${CLERK_SPRITE:-petty-court}"

if ! command -v sprite >/dev/null 2>&1; then
  echo "ERROR: sprite CLI not found on PATH" >&2
  exit 1
fi

if command -v openssl >/dev/null 2>&1; then
  SEAL_VALUE="$(openssl rand -hex 32)"
elif command -v python3 >/dev/null 2>&1; then
  SEAL_VALUE="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
else
  echo "ERROR: neither openssl nor python3 available to generate seal" >&2
  exit 1
fi
TMP_TAR="$(mktemp -t petty-court-XXXXXX.tar.gz)"
trap 'rm -f "$TMP_TAR"' EXIT

echo "[1/6] Packing bailiff and clerk code..."
tar -czf "$TMP_TAR" -C "$ROOT_DIR" bailiff clerk

echo "[2/6] Uploading and installing petty-bailiff..."
sprite config update -o "$ORG" -s "$BAILIFF_SPRITE" --url-auth public
sprite exec --stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c '
  set -euo pipefail
  mkdir -p /home/sprite/app
  rm -rf /home/sprite/app/bailiff
  tar -xzf - -C /home/sprite/app bailiff
' < "$TMP_TAR"

sprite exec --stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c '
  set -euo pipefail
  umask 077
  cat > /home/sprite/.court_seal
' <<< "$SEAL_VALUE"

sprite exec --no-stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c '
  set -euo pipefail
  cd /home/sprite/app
  if [ ! -d .venv ]; then python3 -m venv .venv; fi
  .venv/bin/pip install --index-url https://pypi.org/simple --upgrade pip -q
  .venv/bin/pip install --index-url https://pypi.org/simple -r bailiff/requirements.txt -q
  sprite-env services delete bailiff >/dev/null 2>&1 || true
  sprite-env services create bailiff \
    --cmd /home/sprite/app/.venv/bin/uvicorn \
    --args "bailiff.bailiff_server:app,--host,0.0.0.0,--port,8080" \
    --dir /home/sprite/app \
    --http-port 8080 \
    --no-stream
'

echo "[3/6] Capturing golden-clean checkpoint on petty-bailiff..."
MAX_V="$(sprite exec --no-stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c 'sprite-env checkpoints list' | grep -oE '"id":"v[0-9]+"' | grep -oE '[0-9]+' | sort -n | tail -n 1 || echo "0")"
PREDICTED_ID="v$((MAX_V + 1))"
echo "Writing predicted golden checkpoint ID: $PREDICTED_ID"
sprite exec --stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c '
  set -euo pipefail
  cat > /home/sprite/app/golden_checkpoint.txt
' <<< "$PREDICTED_ID"

CKPT_OUT="$(sprite exec --no-stdin -o "$ORG" -s "$BAILIFF_SPRITE" -- bash -c 'sprite-env checkpoints create --comment "golden-clean"')"
echo "$CKPT_OUT"
ACTUAL_ID="$(echo "$CKPT_OUT" | grep -oE 'v[0-9]+' | tail -n 1)"
if [ "$ACTUAL_ID" != "$PREDICTED_ID" ]; then
  echo "ERROR: predicted $PREDICTED_ID but got $ACTUAL_ID" >&2
  exit 1
fi
echo "Verified golden checkpoint ID embedded cleanly: $ACTUAL_ID"

echo "[4/6] Uploading and installing petty-clerk..."
sprite config update -o "$ORG" -s "$CLERK_SPRITE" --url-auth public
sprite exec --stdin -o "$ORG" -s "$CLERK_SPRITE" -- bash -c '
  set -euo pipefail
  mkdir -p /home/sprite/app/data/audio
  rm -rf /home/sprite/app/clerk
  tar -xzf - -C /home/sprite/app clerk
' < "$TMP_TAR"

sprite exec --stdin -o "$ORG" -s "$CLERK_SPRITE" -- bash -c '
  set -euo pipefail
  umask 077
  cat > /home/sprite/.court_seal
' <<< "$SEAL_VALUE"

sprite exec --no-stdin -o "$ORG" -s "$CLERK_SPRITE" -- bash -c '
  set -euo pipefail
  cd /home/sprite/app
  if [ ! -d .venv ]; then python3 -m venv .venv; fi
  .venv/bin/pip install --index-url https://pypi.org/simple --upgrade pip -q
  .venv/bin/pip install --index-url https://pypi.org/simple -r clerk/requirements.txt -q
  sprite-env services delete clerk >/dev/null 2>&1 || true
  sprite-env services create clerk \
    --cmd /home/sprite/app/.venv/bin/uvicorn \
    --args "clerk.clerk_app:app,--host,0.0.0.0,--port,8080" \
    --dir /home/sprite/app \
    --http-port 8080 \
    --no-stream
'

echo "[5/6] Verifying zero secrets and gateway isolation..."
sprite exec --no-stdin -o "$ORG" -s "$CLERK_SPRITE" -- bash -c '
  echo "CLERK GATEWAY:"
  curl -s http://sprite.internal/v1/gateway/list
  echo
'

echo "[6/6] Checking live health endpoints..."
sleep 2
curl -sS "https://petty-court-b6wzq.sprites.app/api/health"
echo
