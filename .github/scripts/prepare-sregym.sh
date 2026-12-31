#!/usr/bin/env bash
# Prepare a GitHub runner for SREGym: Helm 4, uv, and more inotify limits for the four nodes of its cluster.
set -euo pipefail

archive="$RUNNER_TEMP/helm.tgz"
curl -fsSLo "$archive" https://get.helm.sh/helm-v4.3.3-linux-amd64.tar.gz
echo "6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656  $archive" | sha256sum --check
mkdir "$RUNNER_TEMP/bin"
tar -xzf "$archive" -C "$RUNNER_TEMP/bin" --strip-components=1 linux-amd64/helm
echo "$RUNNER_TEMP/bin" >> "$GITHUB_PATH"
python -m pip install --uploaded-prior-to 2026-12-30T00:00:00Z uv
sudo sysctl -w fs.inotify.max_user_instances=1024 fs.inotify.max_user_watches=1048576
