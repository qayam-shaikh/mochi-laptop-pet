#!/usr/bin/env bash
# Removes Mochi. The ~/.bashrc hook block is removed too.
set -uo pipefail
systemctl --user disable --now laptop-pet.service 2>/dev/null
rm -f "$HOME/.local/share/laptop-pet/mochi.py" "$HOME/.local/bin/pet" "$HOME/.config/systemd/user/laptop-pet.service"
rmdir "$HOME/.local/share/laptop-pet" 2>/dev/null
systemctl --user daemon-reload
if grep -q "laptop-pet hook" "$HOME/.bashrc"; then
  python3 - "$HOME/.bashrc" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
s = re.sub(r"\n?# laptop-pet hook.*?\nfi\n", "\n", s, flags=re.S)
open(p, "w").write(s)
PY
fi
echo "Mochi removed."
