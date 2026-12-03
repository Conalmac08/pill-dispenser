#!/bin/bash
# Starts the pill dispenser app and restarts it if it ever crashes.
# Choosing "Exit to desktop" in Settings (exit code 0) stops it for good.
#
# Auto-update: if this folder is linked to GitHub (see pi-setup.sh), the newest
# code is pulled at boot, after a crash, and whenever the app exits with code 3
# (the app does that by itself when it sees an update and nobody is using it).
#
# Everything runs inside main() so bash reads the whole script before an update
# can replace this file.

main() {
    cd "$(dirname "$(readlink -f "$0")")" || exit 1
    mkdir -p data

    # keep the log from growing forever
    if [ -f data/app.log ] && [ "$(stat -c%s data/app.log)" -gt 1000000 ]; then
        tail -c 200000 data/app.log > data/app.log.tmp && mv data/app.log.tmp data/app.log
    fi

    sleep 3   # let the desktop finish loading first
    pull_update 20   # at boot, give the Wi-Fi up to 20 s to connect
    while true; do
        echo "--- started $(date) ($(git log -1 --format=%h 2>/dev/null || echo no git)) ---" >> data/app.log
        python3 -u app.py >> data/app.log 2>&1
        code=$?
        [ "$code" -eq 0 ] && break
        if [ "$code" -eq 3 ]; then
            echo "--- restarting to install an update ---" >> data/app.log
            pull_update 1
            continue
        fi
        echo "--- exited with code $code, restarting in 3 s ---" >> data/app.log
        sleep 3
        pull_update 1   # a fix may already be on GitHub
    done
}

# pull_update TRIES : fetch the newest code from GitHub (data/ is never touched)
pull_update() {
    [ -d .git ] || return 0
    local i
    for ((i = 1; i <= $1; i++)); do
        if timeout 45 git fetch --quiet origin main >> data/app.log 2>&1; then
            [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] && return 0
            # keep a copy of anything edited by hand on the Pi before it's replaced
            if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
                git diff > "data/local-changes-$(date +%Y%m%d-%H%M%S).patch"
                echo "--- saved local edits to data/local-changes-*.patch ---" >> data/app.log
            fi
            git reset --quiet --hard origin/main >> data/app.log 2>&1 &&
                echo "--- updated to $(git log -1 --format='%h %s') ---" >> data/app.log
            return 0
        fi
        [ "$i" -lt "$1" ] && sleep 1
    done
    echo "--- couldn't reach GitHub, running the code already here ---" >> data/app.log
}

main "$@"
exit
