#!/usr/bin/env bash
# Show or replace the HeetKit Server management token on the Docker host.
# Run as the account that owns the secret file and can use Docker.
# Usage: bash scripts/heetkit-token.sh show|reset [compose-project]
# The project defaults to "heetkit" (compose.yaml); name another instance's project to reach it.
set -euo pipefail

action=${1:-}
project=${2:-heetkit}
if [[ $action != show && $action != reset ]]; then
  echo "Usage: $0 show|reset [compose-project]" >&2
  exit 2
fi

# The running container names the host file behind its management_token secret.
found=()
while read -r id; do
  [[ -n $id ]] || continue
  source=$(docker inspect --format \
    '{{range .Mounts}}{{if eq .Destination "/run/secrets/management_token"}}{{.Source}}{{end}}{{end}}' "$id")
  [[ -z $source ]] || found+=("$id $source")
done < <(docker ps --all --filter label=com.docker.compose.project="$project" \
  --filter label=com.docker.compose.service=bot --format '{{.ID}}')

if (( ${#found[@]} != 1 )); then
  echo "Expected one HeetKit container of project $project with a management_token secret, found ${#found[@]}." >&2
  exit 1
fi
read -r container file <<<"${found[0]}"
if [[ ! -f $file || -L $file ]]; then
  echo "The management token file is missing or is a symbolic link: $file" >&2
  exit 1
fi

if [[ $action == show ]]; then
  cat -- "$file"
  exit 0
fi

token=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
previous=$(cat -- "$file")
restore() {
  # A failed write must not leave an empty or unreadable token behind.
  printf '%s\n' "$previous" > "$file" || true
  chmod 444 -- "$file" || true
  echo "Token reset failed; the previous token was put back." >&2
}
trap restore ERR
chmod 600 -- "$file"
# Rewrite in place: Docker bind-mounts this exact file, so a renamed replacement
# would stay invisible to the container.
printf '%s\n' "$token" > "$file"
chmod 444 -- "$file"
[[ $(cat -- "$file") == "$token" ]]
trap - ERR
# A deliberately stopped bot stays stopped; it reads the new token at its next start.
if [[ $(docker inspect --format '{{.State.Running}}' "$container") == true ]]; then
  docker restart --time 30 "$container" >/dev/null
  echo "HeetKit restarted with a new management token. Every browser, including"
else
  echo "The new token applies when HeetKit next starts (the container is stopped). Every browser, including"
fi
echo "remembered devices, must sign in again. Store it privately:"
echo "$token"
