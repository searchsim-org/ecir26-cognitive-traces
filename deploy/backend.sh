#!/bin/sh
# Usage, in the folder with pyproject.toml: sh deploy/backend.sh SERVICE [COMMAND]
# Brings the code and the packages to origin/main, runs COMMAND and restarts SERVICE, whose port systemd opens. The packages go
# into a copy of .venv, so what runs is not touched before everything is there. If the service does not answer, the code and
# the packages from before come back.
set -eu
trap '' HUP PIPE # goes on when the connection is lost
trap : INT TERM  # ctrl-c counts as a step that failed
say() { echo "$*" || :; }
exchange() { python3 -c 'import ctypes, sys; sys.exit(ctypes.CDLL(None).renameat2(-100, b".venv", -100, b".venv.new", 2) != 0)'; }
runs() { systemctl restart "$1" && curl -fsL -o /dev/null -m 5 --retry 20 --retry-delay 1 --retry-all-errors "http://$address/health"; }
back() { # .before in the packages from before holds their commit. Also for a deployment that was cut off.
  if [ -e .venv.new/.before ]; then exchange; fi
  if [ -e .venv/.before ]; then git reset -q --keep "$(cat .venv/.before)"; rm .venv/.before; fi
}
address=$(systemctl show -p Listen --value "$1.socket" | cut -d ' ' -f 1)
test -n "$address" || { say "$1.socket opens no port"; exit 1; }

if [ -e .venv.new/.before ] || [ -e .venv/.before ]; then
  back
  runs "$1" || say "The version from before does not answer"
fi
git fetch -q origin main
new=$(git rev-parse FETCH_HEAD)
git merge-base --is-ancestor HEAD "$new" || { say "origin/main does not contain the commit of this folder"; exit 1; }

rm -rf .venv.new .deploy
cp -al .venv .venv.new # hard links, which take no space
mkdir .deploy
git show "$new:./pyproject.toml" > .deploy/pyproject.toml
if git cat-file -e "$new:./poetry.lock" 2>/dev/null; then git show "$new:./poetry.lock" > .deploy/poetry.lock
else cp poetry.lock .deploy/; (cd .deploy && poetry lock); fi # keeps the versions that still fit
(venv=$PWD/.venv.new && cd .deploy && VIRTUAL_ENV=$venv poetry sync --only main --no-root --no-interaction --compile)

git rev-parse HEAD > .venv/.before
if git merge -q --ff-only "$new" && exchange && sh -c "${2:-:}" && runs "$1"; then
  rm .venv.new/.before
  cp .deploy/poetry.lock poetry.lock
  rm -rf .venv.new .deploy
  say "$1 answers at $address"
else
  back
  if runs "$1"; then say "The version from before runs again"; else say "The version from before does not answer either"; fi
  say "The new version of $1 did not start"
  exit 1
fi
