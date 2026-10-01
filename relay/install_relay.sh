#!/usr/bin/env bash
# Installs the RemoteDesk relay as a always-on service on Ubuntu/Debian
# (tested layout: Oracle Cloud "Always Free" Ubuntu 22.04/24.04 VM).
#
#   Upload relay_server.py and this file to the VM, then run:
#       sudo bash install_relay.sh            # uses port 443
#       sudo bash install_relay.sh 8443       # or pick another port
set -euo pipefail

PORT="${1:-443}"
DIR=/opt/remotedesk-relay
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ $EUID -ne 0 ]]; then echo "Please run with sudo"; exit 1; fi
command -v python3 >/dev/null || { apt-get update && apt-get install -y python3; }

id remotedesk >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin remotedesk
mkdir -p "$DIR"
install -m 0644 "$HERE/relay_server.py" "$DIR/relay_server.py"

if [[ ! -f "$DIR/relay.json" ]]; then
  KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  printf '{\n  "port": %s,\n  "relay_key": "%s"\n}\n' "$PORT" "$KEY" > "$DIR/relay.json"
fi
chown -R remotedesk:remotedesk "$DIR"
chmod 600 "$DIR/relay.json"
PORT="$(python3 -c "import json; print(json.load(open('$DIR/relay.json'))['port'])")"
KEY="$(python3 -c "import json; print(json.load(open('$DIR/relay.json'))['relay_key'])")"

cat > /etc/systemd/system/remotedesk-relay.service <<EOF
[Unit]
Description=RemoteDesk relay
After=network-online.target
Wants=network-online.target

[Service]
User=remotedesk
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/relay_server.py --config $DIR/relay.json
Restart=always
RestartSec=3
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=$DIR
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

# Oracle's Ubuntu images block incoming ports with iptables; open ours.
if command -v iptables >/dev/null && ! iptables -C INPUT -p tcp --dport "$PORT" -j ACCEPT 2>/dev/null; then
  iptables -I INPUT 1 -p tcp --dport "$PORT" -j ACCEPT
  if command -v netfilter-persistent >/dev/null; then netfilter-persistent save; fi
fi
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow "$PORT"/tcp; fi

systemctl daemon-reload
systemctl enable --now remotedesk-relay
systemctl restart remotedesk-relay
sleep 1
systemctl --no-pager --lines=3 status remotedesk-relay || true

IP="$(curl -s -4 --max-time 5 https://ifconfig.me || hostname -I | awk '{print $1}')"
cat <<EOF

=====================================================================
 RemoteDesk relay is running.

   Relay address : $IP:$PORT
   Relay key     : $KEY      (only the laptop needs this)

 Enter both in RemoteDesk Host -> "Internet access" on your laptop.
 Phones/PCs only need the relay address + the laptop's ID + password.

 Don't forget: in the Oracle Cloud console, add an Ingress Rule for
 TCP port $PORT (source 0.0.0.0/0) to the VM's subnet Security List.

 Logs:    sudo journalctl -u remotedesk-relay -f
 Update:  copy a new relay_server.py here and run this script again.
=====================================================================
EOF
