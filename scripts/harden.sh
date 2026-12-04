#!/bin/bash
# ======================================================================
# TrackFlow — Server Hardening Script
# ======================================================================
# Hardens a fresh Ubuntu/Debian VPS for TrackFlow deployment.
#
# Usage:
#   sudo bash scripts/harden.sh              # Apply all hardening
#   sudo bash scripts/harden.sh --dry-run     # Show what would change
#
# Prerequisites: Docker Engine and docker-compose-plugin installed.
# ======================================================================

set -euo pipefail

DRY_RUN="${DRY_RUN:-false}"
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true

log()  { echo -e "\e[1;32m[✔]\e[0m $*"; }
warn() { echo -e "\e[1;33m[!]\e[0m $*"; }
info() { echo -e "\e[1;34m[*]\e[0m $*"; }
run()  {
  if [[ "$DRY_RUN" == "true" ]]; then
    echo -e "\e[1;33m[dry-run]\e[0m $*"
  else
    "$@"
  fi
}

# ======================================================================
# 1. Create a dedicated non-root deploy user
# ======================================================================
info "=== 1. Non-root deploy user ==="

DEPLOY_USER="${DEPLOY_USER:-trackflow}"
DEPLOY_GROUP="${DEPLOY_GROUP:-trackflow}"

if id "$DEPLOY_USER" &>/dev/null 2>&1; then
  log "User '$DEPLOY_USER' already exists."
else
  run groupadd --system "$DEPLOY_GROUP" 2>/dev/null || true
  run useradd --system --gid "$DEPLOY_GROUP" --create-home --shell /bin/bash "$DEPLOY_USER"
  run usermod -aG docker "$DEPLOY_USER"
  log "Created system user '$DEPLOY_USER' in group '$DEPLOY_GROUP' and added to docker group."
fi

# ======================================================================
# 2. Explicit folder permissions (code, logs, config, data)
# ======================================================================
info "=== 2. Folder permissions ==="

TRACKFLOW_ROOT="${TRACKFLOW_ROOT:-/opt/trackflow}"

if [[ ! -d "$TRACKFLOW_ROOT" ]]; then
  run mkdir -p "$TRACKFLOW_ROOT"
  log "Created root directory $TRACKFLOW_ROOT."
fi

# Code directory — owned by deploy user, readable by group
if [[ ! -d "$TRACKFLOW_ROOT/code" ]]; then
  run mkdir -p "$TRACKFLOW_ROOT/code"
fi
run chown -R "$DEPLOY_USER:$DEPLOY_GROUP" "$TRACKFLOW_ROOT/code"
run chmod 750 "$TRACKFLOW_ROOT/code"
log "Code directory: $TRACKFLOW_ROOT/code — owner=$DEPLOY_USER, mode=750"

# Logs directory — owned by deploy user, restricted
if [[ ! -d "$TRACKFLOW_ROOT/logs" ]]; then
  run mkdir -p "$TRACKFLOW_ROOT/logs"
fi
run chown -R "$DEPLOY_USER:$DEPLOY_GROUP" "$TRACKFLOW_ROOT/logs"
run chmod 750 "$TRACKFLOW_ROOT/logs"
log "Logs directory: $TRACKFLOW_ROOT/logs — owner=$DEPLOY_USER, mode=750"

# Config/secrets directory — owner-only access
if [[ ! -d "$TRACKFLOW_ROOT/config" ]]; then
  run mkdir -p "$TRACKFLOW_ROOT/config"
fi
run chown -R "$DEPLOY_USER:$DEPLOY_GROUP" "$TRACKFLOW_ROOT/config"
run chmod 700 "$TRACKFLOW_ROOT/config"
log "Config directory: $TRACKFLOW_ROOT/config — owner=$DEPLOY_USER, mode=700"

# Data directory (persistent databases) — owned by deploy user
if [[ ! -d "$TRACKFLOW_ROOT/data" ]]; then
  run mkdir -p "$TRACKFLOW_ROOT/data"
fi
run chown -R "$DEPLOY_USER:$DEPLOY_GROUP" "$TRACKFLOW_ROOT/data"
run chmod 750 "$TRACKFLOW_ROOT/data"
log "Data directory: $TRACKFLOW_ROOT/data — owner=$DEPLOY_USER, mode=750"

# .env file — only owner can read
ENV_FILE="${TRACKFLOW_ROOT}/config/.env"
if [[ -f "$ENV_FILE" ]]; then
  run chmod 600 "$ENV_FILE"
  run chown "$DEPLOY_USER:$DEPLOY_GROUP" "$ENV_FILE"
  log ".env file: $ENV_FILE — mode=600, owner=$DEPLOY_USER"
else
  warn ".env file not found at $ENV_FILE. Create it before deploying."
fi

# ======================================================================
# 3. SSH hardening — disable root login, key-only auth
# ======================================================================
info "=== 3. SSH hardening ==="
SSHD_CONFIG="/etc/ssh/sshd_config"
SSHD_BACKUP="${SSHD_CONFIG}.backup.$(date +%Y%m%d)"

if [[ -f "$SSHD_CONFIG" ]]; then
  # Backup original
  if [[ ! -f "$SSHD_BACKUP" ]] && [[ "$DRY_RUN" == "false" ]]; then
    cp "$SSHD_CONFIG" "$SSHD_BACKUP"
    log "Backed up $SSHD_CONFIG to $SSHD_BACKUP"
  fi

  # Disable root login
  if grep -q "^PermitRootLogin" "$SSHD_CONFIG"; then
    run sed -i 's/^PermitRootLogin.*/PermitRootLogin no/' "$SSHD_CONFIG"
  else
    run echo "PermitRootLogin no" >> "$SSHD_CONFIG"
  fi

  # Disable password authentication (key-only)
  if grep -q "^PasswordAuthentication" "$SSHD_CONFIG"; then
    run sed -i 's/^PasswordAuthentication.*/PasswordAuthentication no/' "$SSHD_CONFIG"
  else
    run echo "PasswordAuthentication no" >> "$SSHD_CONFIG"
  fi

  # Disable challenge-response (extra layer)
  if grep -q "^ChallengeResponseAuthentication" "$SSHD_CONFIG"; then
    run sed -i 's/^ChallengeResponseAuthentication.*/ChallengeResponseAuthentication no/' "$SSHD_CONFIG"
  else
    run echo "ChallengeResponseAuthentication no" >> "$SSHD_CONFIG"
  fi

  # Limit SSH protocol to v2
  if grep -q "^Protocol" "$SSHD_CONFIG"; then
    run sed -i 's/^Protocol.*/Protocol 2/' "$SSHD_CONFIG"
  else
    run echo "Protocol 2" >> "$SSHD_CONFIG"
  fi

  # Only allow deploy user to SSH
  if grep -q "^AllowUsers" "$SSHD_CONFIG"; then
    run sed -i "s/^AllowUsers.*/AllowUsers $DEPLOY_USER/" "$SSHD_CONFIG"
  else
    run echo "AllowUsers $DEPLOY_USER" >> "$SSHD_CONFIG"
  fi

  log "SSH hardened: root login disabled, password auth disabled, key-only for $DEPLOY_USER."

  # Reload SSH (non-destructive)
  run systemctl reload sshd || run systemctl reload ssh 2>/dev/null || warn "Could not reload sshd. Do it manually."
else
  warn "sshd_config not found at $SSHD_CONFIG. Skipping SSH hardening."
fi

# ======================================================================
# 4. Firewall — ufw
# ======================================================================
info "=== 4. Firewall — UFW ==="

if command -v ufw &>/dev/null; then
  # Default deny
  run ufw default deny incoming
  run ufw default allow outgoing

  # SSH (only from trusted networks if possible)
  run ufw allow ssh comment 'SSH — deploy user only, key auth'

  # HTTPS — public-facing API
  run ufw allow 443/tcp comment 'HTTPS — API + frontend'

  # HTTP — only if needed for ACME / Let's Encrypt
  run ufw allow 80/tcp comment 'HTTP — ACME challenge, redirect to HTTPS'

  # Application ports — only from specific sources
  # Port 8000: TrackFlow API (internal Docker network only — not exposed at host level)
  # Docker manages its own iptables rules, so host-level UFW can be narrower.

  # Deny everything else explicitly
  run ufw deny 6379/tcp comment 'Redis — denied at host level (internal only)'
  run ufw deny 5555/tcp comment 'Flower — denied at host level (use SSH tunnel)'

  # Enable (non-destructive if already enabled)
  run ufw --force enable

  log "Firewall enabled. Rules:"
  run ufw status verbose
else
  warn "ufw not found. Install with: apt-get install ufw"
fi

# ======================================================================
# 5. Summary
# ======================================================================
echo ""
info "==============================================="
info "  TrackFlow Server Hardening Summary"
info "==============================================="
echo ""
log "Non-root user:      $DEPLOY_USER (in docker group)"
log "Root SSH login:     DISABLED"
log "Password auth:      DISABLED (key-only)"
log "Code directory:     $TRACKFLOW_ROOT/code (750)"
log "Logs directory:     $TRACKFLOW_ROOT/logs (750)"
log "Config directory:   $TRACKFLOW_ROOT/config (700)"
log "Data directory:     $TRACKFLOW_ROOT/data (750)"
log "Firewall:           UFW enabled (SSH, 80, 443 only)"
echo ""
info "Post-hardening steps:"
echo "  1. Add your SSH public key to /home/$DEPLOY_USER/.ssh/authorized_keys"
echo "  2. Test SSH access as $DEPLOY_USER before closing your existing session"
echo "  3. Clone the repository into $TRACKFLOW_ROOT/code"
echo "  4. Copy .env to $TRACKFLOW_ROOT/config/.env and fill secrets"
echo "  5. Deploy: cd $TRACKFLOW_ROOT/code && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
echo ""