#!/bin/bash
# Runs on the server (piped through ssh by .github/workflows/deploy.yml).
# Reads KEY=VALUE lines from /tmp/maxai-new.env and updates /home/ubuntu/deployments/.env:
#   - a key that is not in .env yet is appended
#   - a key that is already there is left exactly as it is
#   - OPENAI_API_KEY is the one exception: it is replaced with the new value
set -e

ENV_FILE="/home/ubuntu/deployments/.env"
NEW="/tmp/maxai-new.env"

[ -f "$NEW" ] || { echo "nothing to sync"; exit 0; }
touch "$ENV_FILE"
cp "$ENV_FILE" "$ENV_FILE.bak-$(date +%Y%m%d%H%M%S)"
# Make sure the last existing line ends with a newline before appending.
if [ -s "$ENV_FILE" ] && [ -n "$(tail -c1 "$ENV_FILE")" ]; then echo >> "$ENV_FILE"; fi

added=""
replaced=""
while IFS= read -r line || [ -n "$line" ]; do
  [ -n "$line" ] || continue
  key="${line%%=*}"
  if [ "$key" = "OPENAI_API_KEY" ]; then
    grep -v '^OPENAI_API_KEY=' "$ENV_FILE" > "$ENV_FILE.tmp" || true
    mv "$ENV_FILE.tmp" "$ENV_FILE"
    printf '%s\n' "$line" >> "$ENV_FILE"
    replaced="$replaced $key"
  elif ! grep -q "^${key}=" "$ENV_FILE"; then
    printf '%s\n' "$line" >> "$ENV_FILE"
    added="$added $key"
  fi
done < "$NEW"

rm -f "$NEW"
echo "added to .env:${added:- (none)}"
echo "replaced in .env:${replaced:- (none)}"
