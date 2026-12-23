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

# The server compose file lists a fixed set of variables, so nothing else in .env reached the container,
# and it ran no intake worker. Once: pass .env to the API, add the worker, share the intake files folder.
COMPOSE="$DEPLOY_DIR/docker-compose.yml"
if [ -f "$COMPOSE" ] && ! grep -q 'env_file' "$COMPOSE"; then
  cp -p "$COMPOSE" "$COMPOSE.bak-$(date +%Y%m%d%H%M%S)"
  IMAGE_LINE=$(grep -m1 -E '^    image:' "$COMPOSE")
  awk -v img="$IMAGE_LINE" '
    /^networks:/ && !worker {
      print "  maxhealth-intake-worker:"
      print img
      print "    env_file:"
      print "    - .env"
      print "    environment:"
      print "    - AGENT_STORAGE_DIR=/app/intake-files"
      print "    volumes:"
      print "    - ./intake-files:/app/intake-files"
      print "    command: [\"sh\", \"-c\", \"alembic -c app/agents/alembic.ini upgrade head && python -m app.agents.worker\"]"
      print "    restart: unless-stopped"
      print "    networks:"
      print "    - maxhealth-ai"
      worker = 1
    }
    { print }
    /^    image:/ && !api {
      print "    env_file:"
      print "    - .env"
      print "    volumes:"
      print "    - ./intake-files:/app/intake-files"
      api = 1
    }
    /^    environment:/ && !storage { print "    - AGENT_STORAGE_DIR=/app/intake-files"; storage = 1 }
  ' "$COMPOSE" > "$COMPOSE.tmp"
  cat "$COMPOSE.tmp" > "$COMPOSE"
  rm -f "$COMPOSE.tmp"
  echo "compose: added env_file .env, intake files volume and the maxhealth-intake-worker service"
fi
# The API's own `environment:` list carries settings that are not in .env (the SQL Server ones among them) and the
# worker fails its startup check without them. Give the worker every entry the API has that it lacks (idempotent).
if [ -f "$COMPOSE" ] && grep -q '^  maxhealth-intake-worker:' "$COMPOSE"; then
  awk '
    function key(l) { sub(/^[[:space:]]*-[[:space:]]*/, "", l); sub(/=.*/, "", l); return l }
    function svc_of(l) { sub(/^[[:space:]]+/, "", l); sub(/:.*/, "", l); return l }
    FNR == 1 { pass++ }
    pass == 1 {
      if ($0 ~ /^  [A-Za-z0-9_-]+:[[:space:]]*$/) { svc = svc_of($0); inenv = 0 }
      else if ($0 ~ /^    environment:[[:space:]]*$/) { inenv = 1; next }
      else if (inenv && $0 ~ /^    -[[:space:]]/) {
        if (svc == "maxhealth-ai") { api[++n] = $0 } else if (svc == "maxhealth-intake-worker") { have[key($0)] = 1 }
        next
      }
      else if (inenv && $0 !~ /^[[:space:]]*(#.*)?$/) { inenv = 0 }
      next
    }
    pass == 2 {
      print
      if ($0 ~ /^  [A-Za-z0-9_-]+:[[:space:]]*$/) svc2 = svc_of($0)
      if (svc2 == "maxhealth-intake-worker" && $0 ~ /^    environment:[[:space:]]*$/) {
        for (i = 1; i <= n; i++) if (!(key(api[i]) in have)) print api[i]
      }
    }
  ' "$COMPOSE" "$COMPOSE" > "$COMPOSE.tmp"
  if ! cmp -s "$COMPOSE.tmp" "$COMPOSE"; then
    cp -p "$COMPOSE" "$COMPOSE.bak-$(date +%Y%m%d%H%M%S)"
    cat "$COMPOSE.tmp" > "$COMPOSE"
    echo "compose: the intake worker now has the API's environment entries"
  fi
  rm -f "$COMPOSE.tmp"
fi
if [ -f "$COMPOSE" ] && ! grep -qE '^\s*- OPENAI_API_KEY=\$\{OPENAI_API_KEY\}' "$COMPOSE"; then
  sed -i -E 's/^(\s*- OPENAI_API_KEY=).*/\1${OPENAI_API_KEY}/' "$COMPOSE"
  echo "compose: OPENAI_API_KEY now comes from .env"
fi
# The containers run as appuser (uid 1000).
mkdir -p "$DEPLOY_DIR/intake-files"
chown 1000:1000 "$DEPLOY_DIR/intake-files"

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
