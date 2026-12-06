# StarNudge first-time system setup. Sourced once by pifinder_post_update.sh.
#
# 1. Compressed RAM swap (zram). PiFinder's software plus a connected phone
#    needs a little more than a 1 GB Raspberry Pi has; compressing idle
#    memory in RAM gives it the headroom without swapping to the SD card.
# 2. The device's own Wi-Fi network becomes "StarNudgeAP".
# 3. The device's network name becomes "starnudge" (http://starnudge.local).
#
# Steps 2 and 3 only touch stock PiFinder values, so a name the owner has
# already chosen is left alone. The Linux user and paths stay "pifinder".

sudo tee /etc/systemd/system/zram-swap.service > /dev/null <<'ZRAM_UNIT'
[Unit]
Description=Compressed RAM swap for StarNudge
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'grep -q zram0 /proc/swaps || (modprobe zram && echo 1G > /sys/block/zram0/disksize && mkswap /dev/zram0 && swapon -p 100 /dev/zram0); sysctl -w vm.swappiness=100'
ExecStop=/sbin/swapoff /dev/zram0

[Install]
WantedBy=multi-user.target
ZRAM_UNIT
sudo systemctl daemon-reload
sudo systemctl enable zram-swap.service
# Start it now too, unless it is already running (it only works once per boot)
if ! grep -q zram0 /proc/swaps
then
    sudo systemctl start zram-swap.service || true
fi

if grep -q '^ssid=PiFinderAP$' /etc/hostapd/hostapd.conf
then
    sudo sed -i 's/^ssid=PiFinderAP$/ssid=StarNudgeAP/' /etc/hostapd/hostapd.conf
fi

if [ "$(hostname)" = "pifinder" ]
then
    # /etc/hosts first, so sudo can still resolve the name once it changes
    if grep -qE '^127\.0\.1\.1[[:space:]]' /etc/hosts
    then
        sudo sed -i -E 's/^(127\.0\.1\.1[[:space:]]+).*$/\1starnudge/' /etc/hosts
    else
        printf '127.0.1.1\tstarnudge\n' | sudo tee -a /etc/hosts > /dev/null
    fi
    sudo hostnamectl set-hostname starnudge
fi
