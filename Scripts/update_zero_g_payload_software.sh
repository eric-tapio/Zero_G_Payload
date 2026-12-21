#!/bin/bash
#
# Updates the Zero G Payload software on this unit to the latest version on GitHub (main branch).
#
# - Checks that GitHub can be reached before changing anything.
# - Local edits to tracked files (for example a setting changed on this unit) are saved
#   with "git stash" before updating and put back afterwards, so they never block an update.
# - A script that was only made executable ("chmod +x") is not counted as a local edit.
# - Changes to committed Python bytecode (__pycache__/*.pyc), which Python rewrites
#   when it runs, are discarded: they are rebuilt automatically.
# - Only fast-forward updates are made, so local commits are never merged or lost.
# - Reports clearly whether the update worked, and which version is now installed.
#
# Everything runs inside main(), so bash has read the whole script before git replaces it.

REPO_DIR="/home/zerog/Zero_G_Payload"
REPO_URL="https://github.com/eric-tapio/Zero_G_Payload.git"
BRANCH="main"
SERVICE_NAME="zero_g_startup.service"
NETWORK_TIMEOUT_SEC=30

waitForKeyAndExit() {
	echo ""
	echo " ~ Press any key to close this window ..."
	read -n 1 -s -r
	exit "$1"
}

fail() {
	echo ""
	echo " ~ ERROR: $1"
	echo " ~ The Zero G Payload software was NOT updated."
	waitForKeyAndExit 1
}

showVersion() {
	git log -1 --format="     %h  %cd  %s" --date=format:"%Y-%m-%d %H:%M"
}

main() {
	echo " ~ Updating Zero G Payload software ..."
	echo ""

	echo " ~ Before connecting to the software server, verify that Wifi is turned ON ..."
	echo " ~ Press any key to continue ..."
	read -n 1 -s -r
	echo ""

	cd "$REPO_DIR" || fail "Could not find the software folder $REPO_DIR"
	git rev-parse --git-dir > /dev/null 2>&1 || fail "$REPO_DIR is not a git repository"

	if [ -n "$(git ls-files --unmerged)" ]; then
		fail "A previous update was left half finished. Run 'cd $REPO_DIR && git status' to see the files involved."
	fi

	echo " ~ Installed version:"
	showVersion
	echo ""

	# Check the connection first, so nothing is changed when Wifi is off
	echo " ~ Connecting to GitHub ..."
	timeout "$NETWORK_TIMEOUT_SEC" git ls-remote --exit-code "$REPO_URL" "refs/heads/$BRANCH" > /dev/null \
		|| fail "Could not reach GitHub. Check that Wifi is ON and connected to the internet, then try again."

	echo " ~ Downloading the latest version ..."
	timeout $((NETWORK_TIMEOUT_SEC * 4)) git fetch "$REPO_URL" "$BRANCH" \
		|| fail "Downloading the latest version failed. Check the Wifi connection and try again."

	if [ "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)" ]; then
		echo ""
		echo " ~ The software is already up to date. Nothing to do."
		echo " ~ Wifi may now be turned OFF ..."
		waitForKeyAndExit 0
	fi

	if ! git merge-base --is-ancestor HEAD FETCH_HEAD; then
		fail "This unit has local commits that are not on GitHub, so it cannot be updated automatically. Run 'cd $REPO_DIR && git log' to see them."
	fi

	# Python rewrites committed bytecode files when it runs; discard those changes, they are rebuilt automatically
	local pyc_files
	pyc_files=$(git diff --name-only HEAD -- '*.pyc')
	if [ -n "$pyc_files" ]; then
		echo "$pyc_files" | xargs -d '\n' git checkout HEAD -- \
			|| fail "Could not reset the Python bytecode files. If the program ran as root, try running this update with sudo."
	fi

	# Files whose only change is being made executable (setup step "chmod +x") are reset;
	# the scripts are made executable again after the update
	local all_changed content_changed mode_only
	all_changed=$(git diff --name-only HEAD | sort)
	content_changed=$(git -c core.fileMode=false diff --name-only HEAD | sort)
	mode_only=$(comm -23 <(echo "$all_changed") <(echo "$content_changed") | sed '/^$/d')
	if [ -n "$mode_only" ]; then
		echo "$mode_only" | xargs -d '\n' git checkout HEAD -- \
			|| fail "Could not reset the script file permissions."
	fi

	# Save any other local edits so they do not block the update
	local stashed=0
	if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
		echo ""
		echo " ~ These files were changed on this unit and will be saved and put back after the update:"
		git status --short --untracked-files=no | sed 's/^/     /'
		git -c user.name="Zero G Payload" -c user.email="zerog@localhost" \
			stash push --quiet -m "Update SW auto-save $(date '+%Y-%m-%d %H:%M:%S')" \
			|| fail "Could not save the local changes."
		stashed=1
	fi

	echo ""
	echo " ~ Installing the latest version ..."
	if ! git merge --ff-only --quiet FETCH_HEAD; then
		if [ "$stashed" -eq 1 ]; then
			git stash pop > /dev/null 2>&1
		fi
		fail "Installing the latest version failed (see the git message above)."
	fi

	local warning=""
	if [ "$stashed" -eq 1 ]; then
		echo ""
		echo " ~ Putting back the local changes ..."
		if ! git stash pop --quiet > /dev/null 2>&1; then
			# The saved edits clash with the new version: keep the new version and keep the edits in the stash
			git reset --hard HEAD > /dev/null
			warning="Your local changes clash with the new version, so they were NOT put back.
     They are saved: run 'cd $REPO_DIR && git stash show -p' to see them, then re-apply them by hand.
     When done, run 'git stash drop' to delete the saved copy."
		fi
	fi

	# Scripts must stay executable for the desktop shortcuts to work
	chmod +x "$REPO_DIR"/Scripts/*.sh 2> /dev/null

	echo ""
	echo " ~ Zero G Payload software update Complete!"
	echo " ~ Now installed:"
	showVersion
	if [ -n "$warning" ]; then
		echo ""
		echo " ~ WARNING: $warning"
	fi

	if systemctl is-active --quiet "$SERVICE_NAME" 2> /dev/null; then
		echo ""
		echo " ~ The experiment is running automatically with the OLD software."
		read -r -p " ~ Restart it now to use the new software? [y/N] " answer
		if [[ "$answer" =~ ^[Yy] ]]; then
			sudo systemctl restart "$SERVICE_NAME" && echo " ~ Restarted." || echo " ~ Restart failed. Reboot the unit to use the new software."
		else
			echo " ~ The new software will be used after the next reboot."
		fi
	fi

	echo ""
	echo " ~ Wifi may now be turned OFF ..."
	waitForKeyAndExit 0
}

main "$@"
