#!/bin/bash
# Game Changer: a Will Sachs Production — launcher
cd "$(dirname "$0")" || exit 1

if ! python3 -c "import anthropic" 2>/dev/null; then
  echo "Installing the Anthropic SDK (one time)..."
  pip3 install --user --quiet anthropic || {
    echo "Could not install 'anthropic'. AI features will be disabled until you run:"
    echo "  pip3 install --user anthropic"
  }
fi

exec python3 server.py
