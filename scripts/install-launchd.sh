#!/bin/sh
# Install the launchd services that keep the bot and the ops scheduler running.
#
# Fills the project folder into deploy/launchd/*.plist.template, checks the result,
# writes it to ~/Library/LaunchAgents and (re)starts each service.
#
#   scripts/install-launchd.sh                 # both services: bot and ops
#   scripts/install-launchd.sh bot             # only com.traveldesk.bot
#   scripts/install-launchd.sh --dry-run       # write to a temp folder; install and start nothing
#   scripts/install-launchd.sh --out DIR ops   # write to DIR; install and start nothing
#
# The project folder is TRAVELDESK_HOME if set, else the folder this script sits in
# (its parent). Run it again after moving the project: it replaces and restarts both.
# Note: the bot starts live. Check DRY_RUN in .env first.
set -eu

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

out="" dry=0 services=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage 0 ;;
    -n|--dry-run) dry=1 ;;
    -o|--out) [ $# -ge 2 ] || usage 2; out=$2; dry=1; shift ;;
    bot|ops) services="$services $1" ;;
    *) echo "Unknown argument: $1" >&2; usage 2 ;;
  esac
  shift
done
[ -n "$services" ] || services="bot ops"

script_dir=$(cd "$(dirname "$0")" && pwd -P)
home=${TRAVELDESK_HOME:-$(dirname "$script_dir")}
[ -d "$home" ] || { echo "TRAVELDESK_HOME is not a folder: $home" >&2; exit 1; }
home=$(cd "$home" && pwd -P)

# Check the folder really is the project, before anything is installed.
for need in .venv/bin/python src/traveldesk deploy/launchd; do
  [ -e "$home/$need" ] || { echo "Not the traveldesk-bot folder (no $need): $home" >&2; exit 1; }
done
case "$home" in
  *'
'*) echo "The project path has a line break in it; move the project first." >&2; exit 1 ;;
esac

# The path goes into XML, through sed: escape for both.
xml=$(printf '%s' "$home" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')
sed_safe=$(printf '%s' "$xml" | sed -e 's/[\\|&]/\\&/g')

if [ "$dry" = 1 ]; then
  dest=${out:-$(mktemp -d "${TMPDIR:-/tmp}/traveldesk-launchd.XXXXXX")}
  mkdir -p "$dest"
else
  dest="$HOME/Library/LaunchAgents"
  mkdir -p "$dest"
fi
uid=$(id -u)

for s in $services; do
  label="com.traveldesk.$s"
  template="$home/deploy/launchd/$label.plist.template"
  [ -f "$template" ] || { echo "Missing template: $template" >&2; exit 1; }
  tmp=$(mktemp "${TMPDIR:-/tmp}/$label.XXXXXX")
  sed "s|__TRAVELDESK_HOME__|$sed_safe|g" "$template" > "$tmp"
  if grep -q "__TRAVELDESK_HOME__" "$tmp"; then
    rm -f "$tmp"; echo "$label: placeholder left after substitution" >&2; exit 1
  fi
  if ! plutil -lint -s "$tmp"; then
    rm -f "$tmp"; echo "$label: generated plist is not valid" >&2; exit 1
  fi
  target="$dest/$label.plist"
  if [ "$dry" = 1 ]; then
    mv "$tmp" "$target"
    echo "$label: written to $target (not installed)"
    continue
  fi
  # Stop the running copy (if any) before replacing its file, then start the new one.
  launchctl bootout "gui/$uid/$label" 2>/dev/null || true
  mv "$tmp" "$target"
  chmod 644 "$target"
  launchctl bootstrap "gui/$uid" "$target"
  echo "$label: installed and started ($target)"
done

if [ "$dry" = 1 ]; then
  echo "Dry run: nothing was installed or started. Files are in $dest"
else
  echo "Project folder: $home"
  echo "Check: launchctl print gui/$uid/com.traveldesk.bot | grep state ; tail -f $home/bot.log"
fi
