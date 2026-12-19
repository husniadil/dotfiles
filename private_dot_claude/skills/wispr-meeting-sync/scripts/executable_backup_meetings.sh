#!/bin/zsh
# Copy ~/meetings to iCloud Drive, under Backups/meetings.
#
# Nothing is ever deleted from the copy. A file the copy already holds is moved to
# replaced/<date>/ before a different version overwrites it, so a bad export (such as
# Wispr withholding old meetings) cannot silently replace the good copy.
#
#   backup_meetings.sh
set -euo pipefail

src="$HOME/meetings/"
dst="$HOME/Library/Mobile Documents/com~apple~CloudDocs/Backups/meetings"

replaced="$dst/replaced/$(date +%Y-%m-%d)"
# -8 keeps non-ASCII names unescaped, since the loop below reads them from the output.
opts=(-a -8 --itemize-changes --exclude=.notion-push.lock --exclude='*.tmp')

mkdir -p "$dst/current"

# iCloud evicts old files from this disk, and a launchd job may not download them back, so
# rsync fails with "Resource deadlock avoided" when it reads the version it is replacing
# (--backup and --whole-file read it too). A rename reads nothing, so move it aside first.
changes=$(/usr/bin/rsync -n "${opts[@]}" "$src" "$dst/current/")
print -r -- "$changes" | while IFS= read -r line; do
  [[ $line == '>f'* && $line != '>f+++++++ '* ]] || continue
  file=${line#* }
  mkdir -p "$replaced/${file:h}"
  mv -f "$dst/current/$file" "$replaced/$file"
done

/usr/bin/rsync "${opts[@]}" "$src" "$dst/current/"
echo "backed up $(ls "$src" | wc -l | tr -d ' ') meetings to $dst/current"
