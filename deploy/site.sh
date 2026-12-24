#!/bin/sh
# Usage, in the folder of the website after `pnpm build`: sh deploy/site.sh [SERVICE]
# Moves everything that the website needs at run time into site/ and deletes the packages and the build output, which only the build needs.
# With SERVICE it also restarts that service, whose port systemd opens. If the new site does not answer, the one from before runs again.
set -eu
trap '' HUP PIPE # goes on when the connection is lost
trap : INT TERM  # ctrl-c counts as a check that failed
say() { echo "$*" || :; }
# site and site.new change names in one step, so there is a complete site/ at any time
exchange() { python3 -c 'import ctypes, sys; sys.exit(ctypes.CDLL(None).renameat2(-100, b"site", -100, b"site.new", 2) != 0)'; }
runs() { systemctl restart "$1" && curl -fsL -o /dev/null -m 5 --retry 10 --retry-delay 1 --retry-all-errors "http://$address/"; }

test -f .next/standalone/server.js
if [ $# = 1 ]; then
  systemctl cat "$1" | grep -q site/server.js || { say "$1 does not start site/server.js"; exit 1; }
  address=$(systemctl show -p Listen --value "$1.socket" | cut -d ' ' -f 1)
  test -n "$address" || { say "$1.socket opens no port"; exit 1; }
fi

# site/.ok marks a site that has answered. After a deployment that was cut off, the last one of them can be in site.new.
if [ -e site.new/.ok ] && [ ! -e site/.ok ]; then
  exchange
  if [ $# = 1 ]; then runs "$1" || say "The site from before does not answer"; fi # nothing uses site.new any more
fi
rm -rf site.new
mv .next/standalone site.new
mv .next/static site.new/.next/static
cp -al public site.new/public # hard links, which take no space
cp "$(dirname "$0")/listen-fd.cjs" site.new/
rm -f site.new/.env* # the service gets its settings from the environment
# Next.js copies these as well. sharp resizes pictures, which next.config turns off, and typescript is for the build.
rm -rf site.new/node_modules/.pnpm/sharp@* site.new/node_modules/.pnpm/@img+* site.new/node_modules/.pnpm/typescript@*
rm -rf .next node_modules

if [ -e site ]; then touch site/.ok; else mkdir site; fi
exchange
if [ $# = 1 ]; then
  if ! runs "$1"; then
    if [ -e site.new/.ok ]; then exchange; if runs "$1"; then say "The site from before runs again"; else say "The site from before does not answer either"; fi; fi
    say "The new site did not answer at $address"
    exit 1
  fi
  touch site/.ok
  rm -f site.new/.ok
fi
rm -rf site.new
