#!/bin/bash
# Runs on the server as root (piped through `ssh ... sudo -n bash -s` by .github/workflows/deploy.yml).
# Reads KEY=VALUE lines from /tmp/maxai-new.env and updates the .env the deployment's compose file uses:
#   - a key that is not in that .env yet is appended
#   - a key that is already there is left exactly as it is
#   - OPENAI_API_KEY is the one exception: it is replaced with the new value
set -e

DEPLOY_DIR="/home/ubuntu/deployments"
NEW="/tmp/maxai-new.env"

[ -f "$NEW" ] || { echo "nothing to sync"; exit 0; }

# The env file named by the compose file's env_file (relative to the deployment folder), else .env there.
ENV_FILE=""
for compose in "$DEPLOY_DIR"/docker-compose.yml "$DEPLOY_DIR"/docker-compose.yaml "$DEPLOY_DIR"/compose.yml "$DEPLOY_DIR"/compose.yaml; do
  [ -f "$compose" ] || continue
  echo "compose file: $compose"
  ref=$(awk '/env_file:/{f=1; sub(/.*env_file:[[:space:]]*/,""); if ($0!="") {print; exit} next} f && /^[[:space:]]*-/{sub(/^[[:space:]]*-[[:space:]]*/,""); print; exit}' "$compose" | tr -d "\"'" | tr -d '[:space:]')
  if [ -n "$ref" ]; then
    case "$ref" in /*) ENV_FILE="$ref" ;; *) ENV_FILE="$DEPLOY_DIR/${ref#./}" ;; esac
  fi
  break
done
[ -n "$ENV_FILE" ] || ENV_FILE="$DEPLOY_DIR/.env"
echo "env file: $ENV_FILE"
# Layout of the deployment (values masked) so the log shows how settings reach the container.
echo "--- files:"; ls -la "$DEPLOY_DIR" | awk '{print $1, $3, $NF}'
for f in "$DEPLOY_DIR"/docker-compose.yml "$DEPLOY_DIR"/deploy.sh; do
  [ -f "$f" ] || continue
  echo "--- $f (values masked):"
  sed -E -e 's/(=).+$/\1…/' -e 's/((KEY|SECRET|PASSWORD|TOKEN)[A-Z_]*:[[:space:]]*).+$/\1…/I' "$f"
done

touch "$ENV_FILE"
cp -p "$ENV_FILE" "$ENV_FILE.bak-$(date +%Y%m%d%H%M%S)"
# Make sure the last existing line ends with a newline before appending.
if [ -s "$ENV_FILE" ] && [ -n "$(tail -c1 "$ENV_FILE")" ]; then echo >> "$ENV_FILE"; fi

added=""
replaced=""
while IFS= read -r line || [ -n "$line" ]; do
  [ -n "$line" ] || continue
  key="${line%%=*}"
  if [ "$key" = "OPENAI_API_KEY" ]; then
    grep -v '^OPENAI_API_KEY=' "$ENV_FILE" > "$ENV_FILE.tmp" || true
    printf '%s\n' "$line" >> "$ENV_FILE.tmp"
    cat "$ENV_FILE.tmp" > "$ENV_FILE"
    rm -f "$ENV_FILE.tmp"
    replaced="$replaced $key"
  elif ! grep -q "^${key}=" "$ENV_FILE"; then
    printf '%s\n' "$line" >> "$ENV_FILE"
    added="$added $key"
  fi
done < "$NEW"

rm -f "$NEW"
echo "added to .env:${added:- (none)}"
echo "replaced in .env:${replaced:- (none)}"
