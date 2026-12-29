#!/bin/bash

###############################################################################
# CoPanel Uninstallation Script
# Removes CoPanel, Nginx configuration, and Systemd service.
#
# Usage: sudo bash uninstall.sh
#
# Test hooks (not needed on a real server):
#   COPANEL_UNINSTALL_MODE=1|2      skip the interactive mode prompt
#   COPANEL_UNINSTALL_CONFIRM=yes   answer the purge confirmation
#   COPANEL_UNINSTALL_ROOT=<dir>    prefix every system path (tests only)
###############################################################################

set -e

# Colors for output
RED=$(echo -e '\033[0;31m')
GREEN=$(echo -e '\033[0;32m')
YELLOW=$(echo -e '\033[1;33m')
BLUE=$(echo -e '\033[0;34m')
NC=$(echo -e '\033[0m') # No Color

# Optional path prefix for tests.
ROOT_PREFIX="${COPANEL_UNINSTALL_ROOT:-}"
ROOT_PREFIX="${ROOT_PREFIX%/}"

# Configuration
CoPanel_USER="copanel"
CoPanel_HOME="${ROOT_PREFIX}/opt/copanel"
NGINX_DIR="${ROOT_PREFIX}/etc/nginx"
NGINX_CONF="${NGINX_DIR}/sites-available/copanel"
NGINX_ENABLED="${NGINX_DIR}/sites-enabled/copanel"
NGINX_CONF_D="${NGINX_DIR}/conf.d/copanel.conf"
SYSTEMD_DIR="${ROOT_PREFIX}/etc/systemd/system"
UPDATE_STATE_DIR="${ROOT_PREFIX}/var/lib/copanel-update"
PRESERVED_DIR="${ROOT_PREFIX}/var/lib/copanel-uninstalled"

log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[ OK ]${NC} $1"
}

log_error() {
    echo -e "${RED}[FAIL]${NC} $1"
}

log_warning() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

# Ensure script is run as root
if [[ $EUID -ne 0 && -z "$ROOT_PREFIX" ]]; then
   log_error "This script must be run as root. Please use sudo."
   exit 1
fi

echo ""
echo "    ╔═══════════════════════════════════════════════════════════════╗"
echo "    ║   CoPanel - Uninstallation Script                             ║"
echo "    ╚═══════════════════════════════════════════════════════════════╝"
echo ""

if [[ -n "${COPANEL_UNINSTALL_MODE:-}" ]]; then
    UNINSTALL_MODE="$COPANEL_UNINSTALL_MODE"
else
    echo -e "${YELLOW}Please select uninstallation mode:${NC}"
    echo "1) Safe Uninstall (Only remove CoPanel and its UI - Keeps websites, Nginx, Docker & user data intact) [Recommended]"
    echo "2) Complete Purge (Remove CoPanel, uninstall the Nginx and Docker packages; website files and other user data are NOT deleted)"
    echo ""
    read -p "Enter your choice (1 or 2, default: 1): " UNINSTALL_MODE < /dev/tty
fi
UNINSTALL_MODE=${UNINSTALL_MODE:-1}

echo ""

if [[ "$UNINSTALL_MODE" == "2" ]]; then
    log_warning "CAUTION: This mode removes CoPanel (including /opt/copanel) and uninstalls the Nginx and Docker packages."
    log_warning "Websites stop being served once Nginx is removed, but website files, databases and other user data outside /opt/copanel are not deleted."
    if [[ -n "${COPANEL_UNINSTALL_CONFIRM:-}" ]]; then
        CONFIRM_PURGE="$COPANEL_UNINSTALL_CONFIRM"
    else
        read -p "Are you sure you want to continue with the purge? (yes/no): " CONFIRM_PURGE < /dev/tty
    fi
    if [[ "$CONFIRM_PURGE" != "yes" ]]; then
        log_info "Reverting back to Safe Uninstall mode."
        UNINSTALL_MODE=1
    fi
fi

echo ""

# Stop and disable a systemd unit if systemd is available.
stop_disable_unit() {
    local unit="$1"
    command -v systemctl >/dev/null 2>&1 || return 0
    if systemctl is-active --quiet "$unit" 2>/dev/null; then
        log_info "Stopping ${unit}..."
        systemctl stop "$unit" &>/dev/null || true
    fi
    if systemctl is-enabled --quiet "$unit" 2>/dev/null; then
        log_info "Disabling ${unit}..."
        systemctl disable "$unit" &>/dev/null || true
    fi
}

# 1. Stopping and disabling Systemd service
stop_disable_unit copanel

DAEMON_RELOAD=0
if [[ -f "${SYSTEMD_DIR}/copanel.service" ]]; then
    log_info "Removing Systemd service file..."
    rm -f "${SYSTEMD_DIR}/copanel.service"
    DAEMON_RELOAD=1
    log_success "Systemd service removed"
fi

# 1b. Detached panel updater (systemd-run --unit=copanel-update) and its state.
stop_disable_unit copanel-update.timer
stop_disable_unit copanel-update.service
UPDATE_UNITS_REMOVED=0
for unit_path in \
    "${SYSTEMD_DIR}/copanel-update.service" \
    "${SYSTEMD_DIR}/copanel-update.timer" \
    "${ROOT_PREFIX}/run/systemd/transient/copanel-update.service" \
    "${ROOT_PREFIX}/run/systemd/transient/copanel-update.timer"
do
    if [[ -e "$unit_path" || -L "$unit_path" ]]; then
        rm -f "$unit_path"
        UPDATE_UNITS_REMOVED=1
    fi
done
for dropin in "${SYSTEMD_DIR}/copanel-update.service.d" "${SYSTEMD_DIR}/copanel-update.timer.d"; do
    if [[ -d "$dropin" ]]; then
        rm -rf "$dropin"
        UPDATE_UNITS_REMOVED=1
    fi
done
for link in "${SYSTEMD_DIR}"/*.wants/copanel-update.service "${SYSTEMD_DIR}"/*.wants/copanel-update.timer; do
    if [[ -L "$link" ]]; then
        rm -f "$link"
        UPDATE_UNITS_REMOVED=1
    fi
done
if command -v systemctl >/dev/null 2>&1; then
    systemctl reset-failed copanel-update.service >/dev/null 2>&1 || true
fi
if [[ -d "$UPDATE_STATE_DIR" ]]; then
    log_info "Removing updater state: ${UPDATE_STATE_DIR}..."
    rm -rf "$UPDATE_STATE_DIR"
    log_success "Updater state removed"
fi
if [[ "$DAEMON_RELOAD" == "1" || "$UPDATE_UNITS_REMOVED" == "1" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload &>/dev/null || true
    fi
    if [[ "$UPDATE_UNITS_REMOVED" == "1" ]]; then
        log_success "copanel-update unit removed"
    fi
fi

# 2. Removing Nginx configuration
if [[ -f "$NGINX_ENABLED" || -L "$NGINX_ENABLED" ]]; then
    log_info "Removing Nginx symlink from sites-enabled..."
    rm -f "$NGINX_ENABLED"
fi

if [[ -f "$NGINX_CONF" || -f "$NGINX_CONF_D" ]]; then
    log_info "Removing Nginx configuration file..."
    rm -f "$NGINX_CONF" "$NGINX_CONF_D"

    # Reload Nginx if it still exists
    if command -v nginx &>/dev/null; then
        nginx -t &>/dev/null && systemctl reload nginx || true
        log_success "Nginx proxy configuration removed and reloaded"
    fi
fi

# Safe mode: website vhosts may still point at files inside /opt/copanel, e.g.
#   auth_basic_user_file /opt/copanel/config/web_auth/<site>.htpasswd;
#   ssl_certificate /opt/copanel/config/ssl/...;
# Deleting those would make nginx fail (Basic Auth HTTP 500 / nginx -t error).
# Copy every referenced path to PRESERVED_DIR and leave a symlink at the old
# location, so vhosts keep working unchanged.
collect_referenced_copanel_paths() {
    local dir f
    for dir in "${NGINX_DIR}/sites-enabled" "${NGINX_DIR}/sites-available" "${NGINX_DIR}/conf.d" "${NGINX_DIR}/snippets"; do
        [[ -d "$dir" ]] || continue
        while IFS= read -r -d '' f; do
            grep -ohE "/opt/copanel(/[A-Za-z0-9._@%+,:=~-]+)+" "$f" 2>/dev/null || true
        done < <(find -L "$dir" -type f -print0 2>/dev/null)
    done
    if [[ -f "${NGINX_DIR}/nginx.conf" ]]; then
        grep -ohE "/opt/copanel(/[A-Za-z0-9._@%+,:=~-]+)+" "${NGINX_DIR}/nginx.conf" 2>/dev/null || true
    fi
}

preserve_referenced_copanel_paths() {
    local ref real rel dest count=0
    local -a refs=()
    mapfile -t refs < <(collect_referenced_copanel_paths | sort -u)
    for ref in "${refs[@]}"; do
        [[ -n "$ref" ]] || continue
        # Map the absolute /opt/copanel path into the (possibly prefixed) home.
        rel="${ref#/opt/copanel/}"
        [[ "$rel" != "$ref" && -n "$rel" ]] || continue
        case "/$rel/" in
            */../*) continue ;;
        esac
        real="${CoPanel_HOME}/${rel}"
        if [[ ! -e "$real" && ! -L "$real" ]]; then
            continue
        fi
        dest="${PRESERVED_DIR}${ref}"
        mkdir -p "$(dirname "$dest")"
        cp -a "$real" "$dest"
        count=$((count + 1))
        log_info "Keeping ${ref} (still referenced by an Nginx config)"
    done
    if [[ "$count" -gt 0 ]]; then
        rm -rf "$CoPanel_HOME"
        for ref in "${refs[@]}"; do
            [[ -n "$ref" ]] || continue
            rel="${ref#/opt/copanel/}"
            [[ "$rel" != "$ref" && -n "$rel" ]] || continue
            case "/$rel/" in
                */../*) continue ;;
            esac
            dest="${PRESERVED_DIR}${ref}"
            [[ -e "$dest" || -L "$dest" ]] || continue
            real="${CoPanel_HOME}/${rel}"
            mkdir -p "$(dirname "$real")"
            ln -s "$dest" "$real"
        done
        # nginx workers must be able to traverse the kept path.
        find "$PRESERVED_DIR" -type d -exec chmod a+rx {} + 2>/dev/null || true
        # Directories left under /opt/copanel only lead to the kept files.
        if [[ -d "$CoPanel_HOME" ]]; then
            find "$CoPanel_HOME" -type d -exec chmod 711 {} + 2>/dev/null || true
            chmod 711 "$CoPanel_HOME" 2>/dev/null || true
        fi
        log_success "Kept ${count} path(s) referenced by Nginx under ${PRESERVED_DIR} (symlinked from /opt/copanel)"
    else
        rm -rf "$CoPanel_HOME"
    fi
}

# 2b. Restore converted CoPanel cron jobs to plain cron lines before deleting $CoPanel_HOME
restore_copanel_cron_jobs() {
    local db="${CoPanel_HOME}/config/cron_manager.db"
    local runner="${CoPanel_HOME}/config/cron_runner.py"
    local fallback="${CoPanel_HOME}/backend/modules/cron_manager/runner.py"
    [[ -f "$db" ]] || return 0
    command -v crontab >/dev/null 2>&1 || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    local script=""
    if [[ -f "$runner" ]]; then
        script="$runner"
    elif [[ -f "$fallback" ]]; then
        script="$fallback"
    else
        return 0
    fi
    log_info "Restoring CoPanel cron jobs to plain crontab lines..."
    if python3 -I -S "$script" --restore-crontab --db "$db"; then
        log_success "CoPanel cron jobs restored to plain crontab lines"
    else
        log_warning "Could not restore CoPanel cron jobs automatically; check crontab -l."
    fi
}

# 3. Removing directories
if [[ -d "$CoPanel_HOME" ]]; then
    restore_copanel_cron_jobs
    log_info "Deleting installation folder: $CoPanel_HOME..."
    if [[ "$UNINSTALL_MODE" == "2" ]]; then
        rm -rf "$CoPanel_HOME"
    else
        preserve_referenced_copanel_paths
    fi
    log_success "Installation folder deleted"
fi

# 4. Deleting service user
if id "$CoPanel_USER" &>/dev/null; then
    log_info "Removing user: $CoPanel_USER..."
    userdel "$CoPanel_USER" || true
    log_success "User removed"
fi

# 5. Full purge: purge OS packages if requested
if [[ "$UNINSTALL_MODE" == "2" ]]; then
    log_info "Purging OS packages (Nginx, Docker)..."

    if command -v apt-get &>/dev/null; then
        apt-get purge -y nginx docker-ce docker-ce-cli containerd.io || true
        apt-get autoremove -y || true
        log_success "Nginx and Docker packages purged (website files and databases were not deleted)"
    elif command -v yum &>/dev/null; then
        yum remove -y nginx docker-ce docker-ce-cli containerd.io || true
        log_success "Nginx and Docker packages removed (website files and databases were not deleted)"
    fi
fi

if [[ "$UNINSTALL_MODE" != "2" ]] && command -v nginx &>/dev/null; then
    if nginx -t &>/dev/null; then
        systemctl reload nginx >/dev/null 2>&1 || true
    else
        log_warning "nginx -t reports an error after uninstall; please check your site configs."
    fi
fi

echo ""
log_success "CoPanel has been successfully uninstalled from this server! ✓"
echo ""
