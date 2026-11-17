#!/usr/bin/env bash

# Strays menu, opened by right clicking the CPU block in the i3 bar.
#
# Lists the orphaned processes still burning CPU that the CPU block found at its last check
# (~/.local/bin/strays -t lines in its flag files, the same ones behind its warning sign):
# command, CPU % of one core averaged over the check, running time, folder. The ones gone
# since are left out. The picked one is killed with its children: SIGTERM, then SIGKILL when
# it is still there after 2 seconds.

source "$(dirname "$(readlink -f "$0")")/lib/rofi_menu.sh"

notify() {
  notify-send -u "${2:-low}" -t 3000 "Strays" "$1" -h string:x-canonical-private-synchronous:strays
}

FLAGS=()
for FLAG in "${XDG_RUNTIME_DIR:-/tmp}"/i3blocks-cpu-stray.*; do
  [[ -f $FLAG && $FLAG != *.new ]] && FLAGS+=("$FLAG")
done

# one bar per screen: the same stray can be in several flag files, keep the first line per PID
STRAYS=()
ENTRIES=()
while IFS=$'\t' read -r PID CPU RUNNING FOLDER COMMAND; do
  # still running, and still the same process (the PID was not reused since the check)
  [ "$(ps -o args= -p "$PID" 2>/dev/null | cut -c1-120)" = "$COMMAND" ] || continue
  RUNNING=$(ps -o etime= -p "$PID" | tr -d ' ')
  STRAYS+=("$PID"$'\t'"$CPU"$'\t'"$RUNNING"$'\t'"$FOLDER"$'\t'"$COMMAND")
  ENTRIES+=($'\t'"${COMMAND:0:60}   $CPU %   $RUNNING   ${FOLDER/#$HOME/\~}")
done < <([ "${#FLAGS[@]}" -gt 0 ] && sort -t $'\t' -k1,1n -u "${FLAGS[@]}" | sort -t $'\t' -k2,2nr)

if [ "${#STRAYS[@]}" -eq 0 ]; then
  notify "No orphaned process burning CPU"
  exit 0
fi

PICK=$(MENU_STYLE=list rofi_menu "Strays" "Select a process to kill it (with its children)" "" "${ENTRIES[@]}") || exit 0
IFS=$'\t' read -r PID _ _ _ COMMAND <<< "${STRAYS[$PICK]}"

kill_tree() {
  local child
  for child in $(pgrep -P "$2"); do
    kill_tree "$1" "$child"
  done
  kill "-$1" "$2" 2>/dev/null
}

kill_tree TERM "$PID"
for _ in 1 2 3 4; do
  kill -0 "$PID" 2>/dev/null || break
  sleep 0.5
done
kill -0 "$PID" 2>/dev/null && kill_tree KILL "$PID"

if kill -0 "$PID" 2>/dev/null; then
  notify "Could not kill $PID: ${COMMAND:0:60}" critical
else
  notify "Killed $PID: ${COMMAND:0:60}"
  # out of the CPU block's list, its warning sign goes away when no other stray is left
  for FLAG in "${FLAGS[@]}"; do
    sed -i "/^$PID\t/d" "$FLAG" 2>/dev/null
    [ -s "$FLAG" ] || rm -f "$FLAG"
  done
fi
