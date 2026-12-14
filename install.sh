#!/usr/bin/env bash
set -euo pipefail

# Install Antigravity Codex Bridge plugin into ~/.gemini/config/plugins/codex-bridge

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${ANTIGRAVITY_PLUGIN_DIR:-${HOME}/.gemini/config/plugins/codex-bridge}"
FORCE=0

for arg in "$@"; do
  case "$arg" in
    --force|-f)
      FORCE=1
      ;;
    --help|-h)
      cat <<'EOF'
Usage: ./install.sh [--force]

Installs the codex-bridge plugin into ~/.gemini/config/plugins/codex-bridge
(or $ANTIGRAVITY_PLUGIN_DIR) and writes absolute Python/script paths into
mcp_config.json so Antigravity can launch the MCP server reliably.

Options:
  -f, --force   Overwrite an existing mcp_config.json if present.
EOF
      exit 0
      ;;
  esac
done

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "Error: python3 (>= 3.9) is required but was not found on PATH." >&2
  exit 1
fi

echo "Installing codex-bridge to: ${TARGET_DIR}"
mkdir -p "${TARGET_DIR}/scripts" "${TARGET_DIR}/rules" "${TARGET_DIR}/skills/codex-delegate"

cp "${SCRIPT_DIR}/plugin.json" "${TARGET_DIR}/plugin.json"
cp "${SCRIPT_DIR}/README.md" "${TARGET_DIR}/README.md"
cp "${SCRIPT_DIR}/scripts/codex_mcp_server.py" "${TARGET_DIR}/scripts/codex_mcp_server.py"
cp "${SCRIPT_DIR}/rules/AGENTS.md" "${TARGET_DIR}/rules/AGENTS.md"
cp "${SCRIPT_DIR}/skills/codex-delegate/SKILL.md" "${TARGET_DIR}/skills/codex-delegate/SKILL.md"
chmod +x "${TARGET_DIR}/scripts/codex_mcp_server.py"

MCP_CONFIG_PATH="${TARGET_DIR}/mcp_config.json"
if [[ -f "${MCP_CONFIG_PATH}" && "${FORCE}" -ne 1 ]]; then
  echo "Keeping existing ${MCP_CONFIG_PATH} (pass --force to overwrite)."
else
  cat > "${MCP_CONFIG_PATH}" <<EOF
{
  "mcpServers": {
    "codex-bridge-server": {
      "command": "${PYTHON_BIN}",
      "args": [
        "${TARGET_DIR}/scripts/codex_mcp_server.py"
      ],
      "env": {
        "CODEX_CLIENT_NAME": "Codex Desktop",
        "CODEX_DEFAULT_SANDBOX": "workspace-write",
        "CODEX_DEFAULT_APPROVAL": "never"
      }
    }
  }
}
EOF
  echo "Wrote ${MCP_CONFIG_PATH} using ${PYTHON_BIN}."
fi

echo ""
echo "Installation complete!"
echo "Next steps:"
echo "  1. Open Antigravity and verify the 'codex-bridge' plugin is enabled in Customizations."
echo "  2. In any conversation, say: '启动 codex-bridge 模式' or 'Start codex-bridge mode'."
