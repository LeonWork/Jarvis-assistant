#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.jarvis.assistant.plist"
SOURCE_PLIST="$SCRIPT_DIR/com.jarvis.assistant.plist"
LABEL=com.jarvis.assistant
BRIDGE_PLIST="$HOME/Library/LaunchAgents/com.jarvis.macbridge.plist"
BRIDGE_LABEL=com.jarvis.macbridge
BRIDGE_EXECUTABLE="$HOME/Applications/Jarvis Mac Bridge.app/Contents/MacOS/JarvisMacBridge"
# OS-supervised health check: a SEPARATE StartInterval agent that watches whether
# the main job is still running. It must live outside the assistant process — an
# in-process monitor can't report its own launchd teardown.
HEALTH_PLIST="$HOME/Library/LaunchAgents/com.jarvis.healthcheck.plist"
HEALTH_SOURCE_PLIST="$SCRIPT_DIR/com.jarvis.healthcheck.plist"
HEALTH_LABEL=com.jarvis.healthcheck
DOMAIN="gui/$(id -u)"

# The repo plists are TEMPLATES: launchd expands nothing inside
# EnvironmentVariables, so the checkout location has to be baked in at install
# time rather than written as $HOME or ~. Render into a temp file and compare
# THAT against the installed copy — comparing the raw template would differ on
# every run and re-copy unsubstituted placeholders over a working agent.
render_plist() {
  sed -e "s|__JARVIS_HOME__|$HOME|g" \
      -e "s|__JARVIS_DIR__|$SCRIPT_DIR|g" "$1" > "$2"
}

install_plist() {
  mkdir -p "$HOME/Library/LaunchAgents"
  local rendered
  rendered="$(mktemp -t jarvis_plist)"
  render_plist "$SOURCE_PLIST" "$rendered"
  if ! cmp -s "$rendered" "$PLIST"; then
    cp "$rendered" "$PLIST"
    echo "Jarvis LaunchAgent configuration updated"
  fi
  rm -f "$rendered"
}

job_loaded() {
  launchctl print "$DOMAIN/$1" >/dev/null 2>&1
}

start_job() {
  local label="$1"
  local plist="$2"
  if job_loaded "$label"; then
    return 0
  fi
  launchctl bootstrap "$DOMAIN" "$plist"
  for _ in {1..50}; do
    if job_loaded "$label"; then
      return 0
    fi
    sleep 0.1
  done
  echo "Failed to start $label" >&2
  return 1
}

stop_job() {
  local label="$1"
  if job_loaded "$label"; then
    launchctl bootout "$DOMAIN/$label"
    # launchd removes jobs asynchronously. Waiting here prevents restart from
    # racing a bootstrap against the old job's teardown.
    for _ in {1..50}; do
      if ! job_loaded "$label"; then
        return 0
      fi
      sleep 0.1
    done
    echo "Failed to stop $label" >&2
    return 1
  fi
}

ensure_bridge_installed() {
  if [[ ! -x "$BRIDGE_EXECUTABLE" || ! -f "$BRIDGE_PLIST" ]]; then
    "$SCRIPT_DIR/scripts/install_mac_bridge.sh"
  fi
}

# Install + (re)load the health-check agent. Opt-in via `install`/`healthcheck
# install` rather than auto-loaded on every `start`: it spawns python3 each tick,
# and the open BTM "max notifications for python3" issue (memory 6/13) is still
# unfixed — so enabling the watchdog stays a deliberate operator action.
install_health_plist() {
  mkdir -p "$HOME/Library/LaunchAgents"
  local rendered
  rendered="$(mktemp -t jarvis_health_plist)"
  render_plist "$HEALTH_SOURCE_PLIST" "$rendered"
  if ! cmp -s "$rendered" "$HEALTH_PLIST"; then
    cp "$rendered" "$HEALTH_PLIST"
    echo "Jarvis health-check LaunchAgent configuration updated"
  fi
  rm -f "$rendered"
  # Reload so a changed StartInterval/program takes effect.
  stop_job "$HEALTH_LABEL"
  start_job "$HEALTH_LABEL" "$HEALTH_PLIST"
}

# ── LAN exposure toggle ──────────────────────────────────────────────────────
# The bind address comes from the plist's EnvironmentVariables: the inline
# `-c` string interpolates --host ${JARVIS_HOST:-127.0.0.1} in BASH, before
# Python starts, so setting JARVIS_HOST in .env has no effect whatsoever.
# Edits target the REPO plist because install_plist() copies it over the
# installed one on every start — editing ~/Library/LaunchAgents directly gets
# silently clobbered on the next restart.
LAN_ON="0.0.0.0"
LAN_OFF="127.0.0.1"
PLIST_BUDDY=/usr/libexec/PlistBuddy

plist_get() {
  "$PLIST_BUDDY" -c "Print :EnvironmentVariables:$2" "$1" 2>/dev/null
}

# What the kernel actually has bound, which is the only authoritative answer.
# Configured intent and running reality diverge whenever the plist was edited
# without a restart, and that gap is exactly what makes "is it exposed?" hard
# to answer from config alone.
observed_bind() {
  local port="$1"
  lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | awk 'NR > 1 {print $9; exit}'
}

# start_all returns once launchd has REGISTERED the job, which is earlier than
# uvicorn actually binding the socket. Reading the port in that gap reports a
# false "server down". Wait for the bind before believing an absence.
wait_for_bind() {
  local port="$1"
  for _ in {1..60}; do
    [[ -n "$(observed_bind "$port")" ]] && return 0
    sleep 0.25
  done
  return 1
}

lan_status() {
  local configured port observed
  configured="$(plist_get "$SOURCE_PLIST" JARVIS_HOST)"
  port="$(plist_get "$SOURCE_PLIST" JARVIS_PORT)"
  port="${port:-8000}"
  observed="$(observed_bind "$port")"

  case "$configured" in
    "$LAN_ON")  echo "LAN mode:   ON  (configured $configured — reachable from other devices)" ;;
    "$LAN_OFF") echo "LAN mode:   OFF (configured $configured — loopback only)" ;;
    *)          echo "LAN mode:   UNKNOWN (configured '$configured')" ;;
  esac

  if [[ -z "$observed" ]]; then
    echo "Listening:  nothing bound on port $port (server down?)"
    return 0
  fi
  echo "Listening:  $observed"

  # Warn on drift rather than letting the configured value speak for reality.
  case "$observed" in
    \*:*)        [[ "$configured" == "$LAN_ON"  ]] || echo "WARNING: bound to all interfaces but plist says '$configured' — restart to apply" ;;
    127.0.0.1:*) [[ "$configured" == "$LAN_OFF" ]] || echo "WARNING: bound to loopback but plist says '$configured' — restart to apply" ;;
  esac
}

set_lan_bind() {
  local target="$1" current
  current="$(plist_get "$SOURCE_PLIST" JARVIS_HOST)"
  if [[ "$current" == "$target" ]]; then
    echo "LAN bind already $target; restarting anyway to ensure it is applied"
  else
    "$PLIST_BUDDY" -c "Set :EnvironmentVariables:JARVIS_HOST $target" "$SOURCE_PLIST" || {
      echo "Failed to update $SOURCE_PLIST" >&2
      return 1
    }
    echo "Set bind address to $target in $(basename "$SOURCE_PLIST")"
  fi
  stop_all
  start_all
  local port
  port="$(plist_get "$SOURCE_PLIST" JARVIS_PORT)"
  wait_for_bind "${port:-8000}" || echo "WARNING: port never bound after restart — check logs/jarvis_error.log" >&2
  echo "Jarvis restarted"
  lan_status
}

start_all() {
  install_plist
  ensure_bridge_installed
  start_job "$BRIDGE_LABEL" "$BRIDGE_PLIST"
  start_job "$LABEL" "$PLIST"
}

stop_all() {
  stop_job "$LABEL"
  stop_job "$BRIDGE_LABEL"
}

case "$1" in
  start)
    start_all
    echo "Jarvis started (server + Mac Bridge)"
    ;;
  stop)
    stop_all
    echo "Jarvis stopped (server + Mac Bridge)"
    ;;
  restart)
    stop_all
    start_all
    echo "Jarvis restarted (server + Mac Bridge)"
    ;;
  status)
    if job_loaded "$LABEL"; then
      echo "Jarvis server: running"
    else
      echo "Jarvis server: stopped"
    fi
    if job_loaded "$BRIDGE_LABEL"; then
      echo "Jarvis Mac Bridge: running"
    else
      echo "Jarvis Mac Bridge: stopped"
    fi
    if job_loaded "$HEALTH_LABEL"; then
      echo "Jarvis health check: loaded"
    else
      echo "Jarvis health check: not loaded (run '$0 healthcheck install')"
    fi
    ;;
  lan)
    case "$2" in
      on)  set_lan_bind "$LAN_ON" ;;
      off) set_lan_bind "$LAN_OFF" ;;
      status|"") lan_status ;;
      *)
        echo "Usage: $0 lan {on|off|status}" >&2
        exit 1
        ;;
    esac
    ;;
  logs)
    tail -f "$SCRIPT_DIR/logs/jarvis.log"
    ;;
  errors)
    tail -f "$SCRIPT_DIR/logs/jarvis_error.log"
    ;;
  install)
    install_plist
    stop_job "$BRIDGE_LABEL"
    "$SCRIPT_DIR/scripts/install_mac_bridge.sh"
    install_health_plist
    echo "Jarvis LaunchAgents installed"
    ;;
  healthcheck)
    case "$2" in
      install) install_health_plist; echo "Health check installed and loaded" ;;
      uninstall) stop_job "$HEALTH_LABEL"; rm -f "$HEALTH_PLIST"; echo "Health check uninstalled" ;;
      status|"")
        if job_loaded "$HEALTH_LABEL"; then echo "Health check: loaded"; else echo "Health check: not loaded"; fi ;;
      *) echo "Usage: $0 healthcheck {install|uninstall|status}" >&2; exit 1 ;;
    esac
    ;;
  health)
    # Recent launchd-job state transitions recorded by the health check.
    N="${2:-15}"
    sqlite3 -header -column "$SCRIPT_DIR/memory/jarvis.db" \
      "SELECT ts, event, status, last_exit, detail FROM service_health \
       ORDER BY id DESC LIMIT $N;" 2>/dev/null \
      || echo "No service_health data yet (health check has not run)."
    ;;
  doctor)
    # Prefer the report produced inside the live launchd-hosted process, because
    # macOS privacy grants are identity-specific. Fall back to a local-process
    # report only when the server is unavailable.
    if curl -fsS "http://127.0.0.1:8000/api/mac-capabilities?refresh=true"; then
      echo
    else
      cd "$SCRIPT_DIR" || exit 1
      exec .venv/bin/python -m tools.mac_capability_doctor
    fi
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|lan {on|off|status}|logs|errors|health [N]|healthcheck {install|uninstall|status}|install|doctor}"
    exit 1
    ;;
esac
