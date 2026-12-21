#!/bin/bash
# Installs the pinned library versions listed in zero_g_payload_requirements.txt (same folder as this script)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sudo pip3 install -r "$SCRIPT_DIR/zero_g_payload_requirements.txt" --break-system-packages
