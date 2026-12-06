#!/usr/bin/bash
# Turn a PiFinder SD card into a StarNudge. Run once, on the Pi, as the
# "pifinder" user, while the Pi is on a Wi-Fi network with internet:
#
#   curl -sL https://raw.githubusercontent.com/JTR616/StarNudge/starnudge/starnudge_install.sh | bash
#
# It switches the PiFinder software in /home/pifinder/PiFinder to the
# StarNudge branch and runs the normal post-update steps (which include the
# one-time StarNudge setup: Wi-Fi name, network name, compressed RAM).
# Your settings, saved sites and observing logs in ~/PiFinder_data are kept.
#
# To go back to stock PiFinder:
#   cd ~/PiFinder && git checkout release && sudo systemctl restart pifinder

REPO_URL="https://github.com/JTR616/StarNudge.git"
BRANCH="starnudge"

cd /home/pifinder/PiFinder || { echo "This does not look like a PiFinder: /home/pifinder/PiFinder is missing."; exit 1; }

if ! git ls-remote --exit-code "$REPO_URL" "$BRANCH" > /dev/null 2>&1
then
    echo "Cannot reach GitHub. The Pi needs internet for this step:"
    echo "open the web page, go to Wi-Fi setup, add your home Wi-Fi and switch"
    echo "the mode to Client, then run this again."
    exit 1
fi

git remote set-url origin "$REPO_URL"
git remote set-branches --add origin "$BRANCH"
if ! git fetch origin "$BRANCH"
then
    echo "StarNudge install FAILED: could not download. Nothing was changed."
    exit 1
fi

if ! git checkout -B "$BRANCH" --track "origin/$BRANCH"
then
    echo "StarNudge install FAILED: could not switch to the StarNudge software."
    echo "The installed software is unchanged. See the git message above."
    exit 1
fi

source /home/pifinder/PiFinder/pifinder_post_update.sh

echo
echo "StarNudge is installed. Restart to finish:  sudo reboot"
echo "After the restart the Wi-Fi network is StarNudgeAP (password: starnudge)"
echo "and the page is"
echo "http://starnudge.local (or http://10.10.10.1 on its own Wi-Fi)."
