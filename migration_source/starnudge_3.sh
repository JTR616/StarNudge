# StarNudge: restart the software by itself if it stops unexpectedly.
# Sourced once by pifinder_post_update.sh.
#
# StarNudge has no screen or keypad, so if the program crashes or is killed
# for running out of memory the only cure used to be pulling the power. These
# drop-ins tell systemd to start it again after 5 seconds. A normal stop
# (shutdown, "systemctl stop") is not a failure and does not trigger it.
# The stock unit files are left untouched; delete the drop-in folders to undo.

for unit in pifinder cedar_detect
do
    sudo mkdir -p "/etc/systemd/system/${unit}.service.d"
    sudo tee "/etc/systemd/system/${unit}.service.d/starnudge-restart.conf" > /dev/null <<'RESTART_DROPIN'
[Service]
Restart=on-failure
RestartSec=5
RESTART_DROPIN
done
sudo systemctl daemon-reload
