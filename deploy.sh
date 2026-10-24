#!/bin/bash
# deploy.sh — copy this repo to raspi84 and run install.sh there.
# Run on the desktop:  ./deploy.sh [pi-ip] [script]
#   ./deploy.sh                                  base install (install.sh)
#   ./deploy.sh 198.51.100.84 install-owrx.sh   OpenWebRX+ add-on
set -euo pipefail

PI=${1:-198.51.100.84}
SCRIPT=${2:-install.sh}
[ -f "$(dirname "$0")/$SCRIPT" ] || { echo "No such script: $SCRIPT"; exit 1; }
cd "$(dirname "$0")"

TAR=$(mktemp --suffix=.tar.gz)
trap 'rm -f "$TAR"' EXIT
tar --exclude=.git -czf "$TAR" .

scp "$TAR" "user@$PI:/tmp/reticulum-cyberdeck.tar.gz"
ssh "user@$PI" 'mkdir -p ~/reticulum-cyberdeck && tar -xzf /tmp/reticulum-cyberdeck.tar.gz -C ~/reticulum-cyberdeck && rm /tmp/reticulum-cyberdeck.tar.gz'
ssh -t "user@$PI" "sudo bash ~/reticulum-cyberdeck/$SCRIPT"
