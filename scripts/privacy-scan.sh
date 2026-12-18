#!/usr/bin/env bash
# Fails if tracked files mention personal names, hosts, paths or projects from the private original.
# Patterns live in scripts/privacy-patterns.txt (one extended regex per line, case-insensitive) plus an optional
# local, untracked .privacy-extra.txt for names you don't want to commit even as patterns.
set -euo pipefail
cd "$(dirname "$0")/.."
pats=(scripts/privacy-patterns.txt)
[ -f .privacy-extra.txt ] && pats+=(.privacy-extra.txt)
[ -n "${BOUNCER_PRIVACY_EXTRA:-}" ] && [ -f "$BOUNCER_PRIVACY_EXTRA" ] && pats+=("$BOUNCER_PRIVACY_EXTRA")
[ -f "$HOME/.config/bouncer-privacy-extra.txt" ] && pats+=("$HOME/.config/bouncer-privacy-extra.txt")
[ -n "${BOUNCER_PRIVACY_EXTRA:-}" ] && [ -f "$BOUNCER_PRIVACY_EXTRA" ] && pats+=("$BOUNCER_PRIVACY_EXTRA")
files=$(git ls-files -co --exclude-standard | grep -vE '^scripts/privacy-(scan\.sh|patterns\.txt)$' || true)
[ -z "$files" ] && exit 0
hits=0
for p in "${pats[@]}"; do
  while IFS= read -r re; do
    [ -z "$re" ] && continue
    case "$re" in \#*) continue;; esac
    if out=$(printf '%s\n' "$files" | xargs -d '\n' grep -nIiE -- "$re" 2>/dev/null); then
      echo "privacy: /$re/ matched:"; echo "$out" | head -20; hits=1
    fi
  done < "$p"
done
if [ "$hits" = 1 ]; then echo "privacy scan FAILED"; exit 1; fi
echo "privacy scan ok"
