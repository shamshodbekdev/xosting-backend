#!/usr/bin/env bash
# Server hardening for the ISPmanager/CloudLinux host (root). Safe to re-run.
#   fail2ban jails (scanners, WordPress, mail, FTP, recidive) + 10-min log-list refresh
#   kernel/network sysctl hardening
#   ClamAV report-only scans of hosting accounts (daily changed files, weekly full)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
install -m 644 xosting-scanners.conf xosting-wp-login.conf /etc/fail2ban/filter.d/
install -m 644 90-xosting.local 91-xosting-hardening.local /etc/fail2ban/jail.d/
install -m 644 95-xosting-hardening.conf /etc/sysctl.d/
install -m 755 xosting-f2b-refresh xosting-malware-scan /usr/local/sbin/
install -m 644 xosting-f2b-refresh.service xosting-f2b-refresh.timer \
  xosting-malware-scan-recent.service xosting-malware-scan-recent.timer \
  xosting-malware-scan-full.service xosting-malware-scan-full.timer /etc/systemd/system/
rpm -q clamav clamav-freshclam > /dev/null || dnf -y install clamav clamav-freshclam
sed -i 's/^Example/#Example/' /etc/freshclam.conf
sysctl -q -p /etc/sysctl.d/95-xosting-hardening.conf
fail2ban-client -t > /dev/null
systemctl daemon-reload
systemctl enable --now clamav-freshclam xosting-f2b-refresh.timer \
  xosting-malware-scan-recent.timer xosting-malware-scan-full.timer
systemctl restart fail2ban
echo "hardening installed"
