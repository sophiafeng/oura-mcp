#!/bin/bash
# Reads the Oura client ID/secret from the macOS Keychain (service "oura-mcp")
# and runs the given command with them in its environment. Nothing is written to disk.
#   Store once:  security add-generic-password -U -s oura-mcp -a client_id -w
#                security add-generic-password -U -s oura-mcp -a client_secret -w
set -euo pipefail
OURA_CLIENT_ID="$(security find-generic-password -s oura-mcp -a client_id -w)" || {
  echo "Oura client_id not found in Keychain (service oura-mcp)" >&2; exit 1; }
OURA_CLIENT_SECRET="$(security find-generic-password -s oura-mcp -a client_secret -w)" || {
  echo "Oura client_secret not found in Keychain (service oura-mcp)" >&2; exit 1; }
export OURA_CLIENT_ID OURA_CLIENT_SECRET
exec "$@"
