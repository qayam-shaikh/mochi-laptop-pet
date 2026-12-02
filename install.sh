#!/usr/bin/env bash
# Installs Mochi for the current user: the pet, the `pet` command, a systemd user service
# (starts at login) and an optional ~/.bashrc hook so it reacts to long terminal commands.
set -euo pipefail
cd "$(dirname "$0")"
python3 -c 'import gi; gi.require_version("Gtk", "3.0"); import cairo' 2>/dev/null || {
  echo "Needs PyGObject + pycairo:  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 x11-utils"; exit 1; }
install -Dm644 mochi.py "$HOME/.local/share/laptop-pet/mochi.py"
install -Dm755 pet "$HOME/.local/bin/pet"
install -Dm644 laptop-pet.service "$HOME/.config/systemd/user/laptop-pet.service"
if ! grep -q "laptop-pet hook" "$HOME/.bashrc" 2>/dev/null; then
  cp "$HOME/.bashrc" "$HOME/.bashrc.before-mochi" 2>/dev/null || true
  { echo; cat bashrc-hook.sh; } >> "$HOME/.bashrc"
  echo "Added the terminal hook to ~/.bashrc (backup: ~/.bashrc.before-mochi). Open a new terminal to use it."
fi
systemctl --user daemon-reload
systemctl --user enable --now laptop-pet.service
echo "Mochi is running. Try: pet demo"
