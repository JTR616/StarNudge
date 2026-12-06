#! /usr/bin/bash
cd /home/pifinder/PiFinder || exit 1
# StarNudge follows the "starnudge" branch of its own repository
git checkout starnudge
if ! git pull
then
    echo "StarNudge software update FAILED: the new version could not be downloaded."
    echo "The currently installed version is unchanged. See the git error above."
    exit 1
fi
source /home/pifinder/PiFinder/pifinder_post_update.sh

echo "StarNudge software update complete, please restart the Pi"
