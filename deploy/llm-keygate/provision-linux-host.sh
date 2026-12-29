#!/usr/bin/env bash
# Hardened Linux host provisioner for zero-secret TechPulse OS + llm-keygate.
#
# Creates a dedicated unprivileged `keygate` system account, installs static
# routes into /etc/llm-keygate (0750), mints a 0440 caller token at
# /etc/llm-keygate/callers/techpulse.token shared read-only with the TechPulse
# container GID (default 1000, matching Dockerfile USER app), prompts interactively via hidden tty read
# (`read -r -s`) for upstream Gemini / OpenRouter keys stored as 0600
# keygate-owned files, and enables a loopback-only systemd unit on
# 127.0.0.1:4195.

set -euo pipefail
umask 077

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "error: provision-linux-host.sh must be run as root." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROUTES_SRC="${SCRIPT_DIR}/routes.techpulse.json"
KEYGATE_SRC_DIR="${LLM_KEYGATE_SRC_DIR:-/opt/llm-keygate}"
KEYGATE_ETC="/etc/llm-keygate"
KEYGATE_KEYS_DIR="${KEYGATE_ETC}/keys"
KEYGATE_CALLERS_DIR="${KEYGATE_ETC}/callers"
KEYGATE_USER="keygate"
TECHPULSE_CONTAINER_GID="${TECHPULSE_CONTAINER_GID:-1000}"
KEYGATE_BIND_HOST="127.0.0.1"
KEYGATE_BIND_PORT="4195"
PYTHON_BIN="${KEYGATE_PYTHON_BIN:-/usr/bin/python3}"

if [[ ! -f "${ROUTES_SRC}" ]]; then
  echo "error: missing route manifest at ${ROUTES_SRC}" >&2
  exit 1
fi

if [[ ! -f "${KEYGATE_SRC_DIR}/src/server.py" ]]; then
  echo "error: llm-keygate checkout not found at ${KEYGATE_SRC_DIR}/src/server.py" >&2
  echo "hint: git clone https://github.com/devttyac/llm-keygate.git ${KEYGATE_SRC_DIR}" >&2
  exit 1
fi

if ! id -u "${KEYGATE_USER}" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "${KEYGATE_USER}"
fi

install -d -o root -g "${KEYGATE_USER}" -m 0750 "${KEYGATE_ETC}"
install -d -o root -g "${KEYGATE_USER}" -m 0750 "${KEYGATE_KEYS_DIR}"
install -d -o root -g "${TECHPULSE_CONTAINER_GID}" -m 0750 "${KEYGATE_CALLERS_DIR}"

install -o root -g "${KEYGATE_USER}" -m 0640 "${ROUTES_SRC}" "${KEYGATE_ETC}/routes.json"

TOKEN_PATH="${KEYGATE_CALLERS_DIR}/techpulse.token"
if [[ ! -s "${TOKEN_PATH}" ]]; then
  "${PYTHON_BIN}" -I -c 'import secrets; print(secrets.token_urlsafe(36))' > "${TOKEN_PATH}.tmp"
  chown "${KEYGATE_USER}:${TECHPULSE_CONTAINER_GID}" "${TOKEN_PATH}.tmp"
  chmod 0440 "${TOKEN_PATH}.tmp"
  mv -f "${TOKEN_PATH}.tmp" "${TOKEN_PATH}"
  echo "Minted caller token at ${TOKEN_PATH} (0440, ${KEYGATE_USER}:${TECHPULSE_CONTAINER_GID})."
else
  chown "${KEYGATE_USER}:${TECHPULSE_CONTAINER_GID}" "${TOKEN_PATH}"
  chmod 0440 "${TOKEN_PATH}"
  echo "Retained existing caller token at ${TOKEN_PATH}."
fi

write_provider_key() {
  local key_id="$1"
  local prompt_label="$2"
  local target_file="${KEYGATE_KEYS_DIR}/${key_id}.key"
  local secret_val=""

  if [[ -s "${target_file}" && "${ROTATE_KEYS:-0}" != "1" ]]; then
    chown "${KEYGATE_USER}:${KEYGATE_USER}" "${target_file}"
    chmod 0600 "${target_file}"
    echo "Retained existing ${key_id} key at ${target_file} (set ROTATE_KEYS=1 to replace)."
    return 0
  fi

  read -r -s -p "${prompt_label} (leave blank to skip): " secret_val </dev/tty
  echo "" >/dev/tty
  if [[ -z "${secret_val}" ]]; then
    echo "Skipped ${key_id} key."
    return 0
  fi

  printf '%s\n' "${secret_val}" > "${target_file}.tmp"
  unset secret_val
  chown "${KEYGATE_USER}:${KEYGATE_USER}" "${target_file}.tmp"
  chmod 0600 "${target_file}.tmp"
  mv -f "${target_file}.tmp" "${target_file}"
  echo "Stored ${key_id} key at ${target_file} (0600, ${KEYGATE_USER}:${KEYGATE_USER})."
}

if [[ "${NONINTERACTIVE:-0}" != "1" && -e /dev/tty ]]; then
  write_provider_key "gemini" "Enter upstream Gemini API key"
  write_provider_key "openrouter" "Enter upstream OpenRouter API key"
fi

"${PYTHON_BIN}" -I -B "${KEYGATE_SRC_DIR}/src/config.py" \
  --validate "${KEYGATE_ETC}/routes.json"

UNIT_PATH="/etc/systemd/system/llm-keygate.service"
cat > "${UNIT_PATH}.tmp" <<EOF
[Unit]
Description=Loopback LLM Keygate Daemon for TechPulse OS
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${KEYGATE_USER}
Group=${KEYGATE_USER}
SupplementaryGroups=${TECHPULSE_CONTAINER_GID}
WorkingDirectory=${KEYGATE_SRC_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=LLM_KEYGATE_CONFIG=${KEYGATE_ETC}/routes.json
Environment=LLM_KEYGATE_KEY_DIR=${KEYGATE_KEYS_DIR}
Environment=LLM_KEYGATE_CALLER_DIR=${KEYGATE_CALLERS_DIR}
ExecStart=${PYTHON_BIN} -I -B ${KEYGATE_SRC_DIR}/src/server.py
Restart=on-failure
RestartSec=2s
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadOnlyPaths=${KEYGATE_ETC} ${KEYGATE_SRC_DIR}
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LockPersonality=true
MemoryDenyWriteExecute=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "${UNIT_PATH}.tmp"
mv -f "${UNIT_PATH}.tmp" "${UNIT_PATH}"

systemctl daemon-reload
systemctl enable --now llm-keygate.service
echo "llm-keygate.service enabled and listening on ${KEYGATE_BIND_HOST}:${KEYGATE_BIND_PORT}."
