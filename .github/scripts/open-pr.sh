#!/usr/bin/env bash
# Commit a folder to a new branch, and open a pull request for it.
#   open-pr.sh <branch> <folder> <title> <file with the text>
set -euo pipefail

branch="$1" folder="$2" title="$3" body="$4"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git switch -c "$branch"
git add --all "$folder"
git commit -m "$title"
git push origin "$branch"
cat "$body" >> "$GITHUB_STEP_SUMMARY"
if url="$(gh pr create --base main --head "$branch" --title "$title" --body-file "$body")"; then
  printf '\n[Review the pull request](%s)\n' "$url" >> "$GITHUB_STEP_SUMMARY"
else
  # The branch is there, so nothing is lost.
  printf '\nGitHub did not let this workflow open a pull request. Allow it in the settings of the repository, under Actions, General.\n\n[Open it yourself](%s)\n' \
    "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/compare/main...$branch?expand=1" >> "$GITHUB_STEP_SUMMARY"
  echo "::warning::The results are on the branch $branch, without a pull request. The summary says why."
fi
