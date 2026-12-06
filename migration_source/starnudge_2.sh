# StarNudge: put a password on the device's own Wi-Fi network (WPA2).
# Sourced once by pifinder_post_update.sh.
#
# Stock PiFinder serves an open network. This adds WPA2 with the passphrase
# "starnudge" (WPA2 passphrases must be 8 to 63 characters). A network that
# already has WPA settings is left alone, so a passphrase the owner chose
# is never overwritten. Takes effect at the next restart.
#
# To change it later: edit wpa_passphrase in /etc/hostapd/hostapd.conf
# (sudo nano /etc/hostapd/hostapd.conf), keep it 8 to 63 characters, reboot.

if ! grep -q '^wpa=' /etc/hostapd/hostapd.conf
then
    printf '\nwpa=2\nwpa_passphrase=starnudge\nwpa_key_mgmt=WPA-PSK\nrsn_pairwise=CCMP\n' | sudo tee -a /etc/hostapd/hostapd.conf > /dev/null
fi
