#!/usr/bin/env bash
# Run a command that needs the Gemini key. Shows its output only if the key is in neither the output nor the folder.
#   with-key.sh <folder that the command writes to> <command> [arguments]
set -euo pipefail

folder="$1"
shift
GEMINI_API_KEY="${GEMINI_API_KEY//[[:space:]]/}"  # A saved secret can end with a line break.
if [ -z "$GEMINI_API_KEY" ]; then
  echo "The sregym-recording environment has no GEMINI_API_KEY secret." >&2
  exit 1
fi
mkdir -p "$folder"
output="$RUNNER_TEMP/output.txt"
status=0
"$@" > "$output" 2>&1 || status=$?
found=0
grep -rlF -e "$GEMINI_API_KEY" "$output" "$folder" > "$RUNNER_TEMP/found.txt" || found=$?
if [ "$found" -ne 1 ]; then  # 0 is a match, and 2 is a failed search.
  while IFS= read -r file; do rm -f "$file"; done < "$RUNNER_TEMP/found.txt"
  rm -f "$output"
  echo "The API key is in the output or in a file, or the search for it failed. What held it was deleted." >&2
  exit 1
fi
cat "$output"
exit "$status"
