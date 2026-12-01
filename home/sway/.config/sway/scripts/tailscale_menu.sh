#!/usr/bin/env bash

# Tailscale menu, opened by clicking the tailscale icon in the bar.
#
# Connect/disconnect, pick an exit node, get the files sent to this machine (Taildrop),
# copy its IP, open the admin console. Picking a peer offers what makes sense for it:
# computers SSH (regular or Tailscale SSH) and remote desktop (RDP, with Remmina), linux
# ones their camera and microphone; your own devices (phones too) receive files; all
# copy their IP and have settings. Changing the state without sudo needs the user to be
# the tailscale operator (once): sudo tailscale set --operator=$USER
#
# Settings: ~/.config/tailscale-menu.json, per peer (by its tailnet name) the name shown
# here, the SSH user, the camera and the microphone, and the SSH users already typed:
#   { "users": ["alex"], "peers": { "alex-t14": { "name": "T14", "user": "alex",
#     "camera": "/dev/video0", "microphone": "default" } } }

source "$(dirname "$(readlink -f "$0")")/lib/rofi_menu.sh"

BAR_SIGNAL=12  # signal= of the [tailscale] block in the i3blocks config
SETTINGS="$HOME/.config/tailscale-menu.json"

notify() {
  notify-send -u "${2:-low}" -t 3000 "Tailscale" "$1" -h string:x-canonical-private-synchronous:tailscale
}

refresh_bar() {
  pkill -RTMIN+$BAR_SIGNAL i3blocks
}

run() {
  local err
  if err=$(tailscale "$@" 2>&1); then
    return 0
  fi
  notify "$err" critical
  return 1
}

copy() {
  printf '%s' "$1" | wl-copy
  notify "Copied $1"
}

# #{ settings: ~/.config/tailscale-menu.json

# setting PEER KEY: prints the setting, nothing when unset
setting() {
  jq -r --arg p "$1" --arg k "$2" '.peers[$p][$k] // empty' "$SETTINGS" 2>/dev/null
}

# edit_settings FILTER JQ_ARGS...: rewrites the settings through the jq filter
edit_settings() {
  local filter=$1 current
  shift
  current=$(cat "$SETTINGS" 2>/dev/null)
  [ -n "$current" ] || current='{}'
  jq "$@" "$filter" <<< "$current" > "$SETTINGS.tmp" && mv "$SETTINGS.tmp" "$SETTINGS"
}

# set_setting PEER KEY VALUE: an empty VALUE removes the setting
set_setting() {
  edit_settings 'if $v == "" then del(.peers[$p][$k]) else .peers[$p][$k] = $v end' \
    --arg p "$1" --arg k "$2" --arg v "$3"
}

# remember_user USER: first of the users offered next time, the last 10 are kept
remember_user() {
  edit_settings '.users = ([$u] + ((.users // []) - [$u]))[:10]' --arg u "$1"
}

# #}

# ask PROMPT MESSAGE [TYPED]: a rofi list of the lines of stdin, where something else can be
# typed (prefilled with TYPED). Prints the picked or typed text, fails when cancelled.
ask() {
  local lines
  lines=$(cat)
  rofi -dmenu -i -p "$1" -mesg "$2" -filter "${3:-}" -theme "$MENU_ROFI_DIR/menu-list.rasi" \
    -theme-str "listview { lines: $(grep -c . <<< "$lines"); }" < <(printf '%s' "$lines")
}

# in_terminal TITLE COMMAND...: in a kitty that stays open when the command fails, to read why
in_terminal() {
  local title=$1
  shift
  setsid -f kitty --title "$title" bash -c '"$@" || read -rsn1 -p "Ended with an error, press a key to close"' _ "$@" >/dev/null 2>&1
}

# #{ peer_menu NAME IP OS TAILSCALE_SSH OWNER

# peer_state IP: "online", or why it is not ("offline, last seen 2 h ago"). Asked to
# tailscale each time, the list of the peers may be older.
peer_state() {
  local backend online seen ago
  IFS=$'\t' read -r backend online seen < <(tailscale status --json 2>/dev/null | jq -r --arg ip "$1" \
    '[.BackendState, (.Peer[]? | select(.TailscaleIPs[0] == $ip) | .Online, (.LastSeen // ""))] | @tsv')
  if [ "$backend" != "Running" ]; then
    echo "unreachable, Tailscale is not connected here"
  elif [ "$online" == "true" ]; then
    echo "online"
  elif seen=$(date -d "$seen" +%s 2>/dev/null) && [ "$seen" -gt 0 ]; then
    ago=$(( $(date +%s) - seen ))
    if (( ago < 3600 )); then ago="$(( ago / 60 )) min"
    elif (( ago < 172800 )); then ago="$(( ago / 3600 )) h"
    else ago="$(( ago / 86400 )) days"
    fi
    echo "offline, last seen $ago ago"
  else
    echo "offline"
  fi
}

# reachable NAME IP: fails with a notification when the peer is not online
reachable() {
  local state
  state=$(peer_state "$2")
  [ "$state" == "online" ] && return 0
  notify "$1 is $state" normal
  return 1
}

# known_users: the users already typed (last first), yours, the ones of ~/.ssh/config
known_users() {
  { jq -r '.users[]?' "$SETTINGS" 2>/dev/null
    echo "$USER"
    awk 'tolower($1) == "user" { print $2 }' ~/.ssh/config 2>/dev/null
  } | awk 'NF && !seen[$0]++'
}

# peer_user NAME: prints the user on the peer: its default one (settings), else asks
peer_user() {
  local user
  user=$(setting "$1" user)
  if [ -z "$user" ]; then
    user=$(known_users | ask "User on $1" "Ctrl+Enter: use what is typed   ·   a default user: Settings of $1") || return 1
    [ -n "$user" ] || return 1
    remember_user "$user"
  fi
  echo "$user"
}

# is_taildrop_target IP: files can be sent to the peer (your own devices)
is_taildrop_target() {
  tailscale file cp --targets 2>/dev/null | cut -f1 | grep -qxF "$1"
}

# send_files NAME IP: picked in a file chooser, sent with Taildrop
send_files() {
  local files
  mapfile -t files < <(zenity --file-selection --multiple --separator=$'\n' --title="Send to $1" 2>/dev/null)
  [ "${#files[@]}" -gt 0 ] || return
  notify "Sending ${#files[@]} file(s) to $1..."
  run file cp "${files[@]}" "$2:" && notify "Sent to $1:\n$(basename -a "${files[@]}")" normal
}

# remote_devices NAME IP camera|microphone: the devices of the peer, "DEVICE<TAB>description"
# per line, over SSH with keys only: nothing when offline or when SSH asks for a password
remote_devices() {
  local user cmd
  user=$(peer_user "$1") || return 1
  case $3 in
    # the capture node of each camera (index 0, the others are metadata)
    camera) cmd='for d in /sys/class/video4linux/video*; do [ "$(cat "$d/index")" = 0 ] && printf "/dev/%s\t%s\n" "${d##*/}" "$(cat "$d/name")"; done' ;;
    microphone) cmd='ffmpeg -hide_banner -sources pulse 2>/dev/null | grep -v "\.monitor " | sed -n "s/^[* ] \([^ ]*\) \[\(.*\)\].*/\1\t\2/p"' ;;
  esac
  timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 "$user@$2" "$cmd" 2>/dev/null
}

# pick_device NAME IP camera|microphone: asks for the device among the ones of the peer
pick_device() {
  local NAME=$1 IP=$2 KIND=$3 devices fallback first last mesg
  if [ "$(peer_state "$IP")" == "online" ]; then
    notify "Listing the ${KIND}s of $NAME..."
    devices=$(remote_devices "$NAME" "$IP" "$KIND" | awk -F'\t' '{ printf "%s   %s\n", $1, $2 }')
  fi
  mesg="The ${KIND}s of $NAME   ·   Ctrl+Enter: use what is typed"
  if [ -z "$devices" ]; then
    mesg="Could not list the ${KIND}s of $NAME (offline, or SSH asks for a password): pick or type one"
    [ "$KIND" == camera ] && fallback=$'/dev/video0\n/dev/video1\n/dev/video2'
  fi
  [ "$KIND" == microphone ] && first="default   the default microphone of $NAME" && last="off   no sound"
  printf '%s\n' "$first" "$devices" "$fallback" "$last" | awk 'NF' | ask "${KIND^}" "$mesg" | awk '{ print $1 }'
}

# peer_settings NAME IP OS: name shown here, SSH user, camera and microphone (linux)
peer_settings() {
  local NAME=$1 IP=$2 OS=$3
  local SHOWN DEFAULT_USER CAMERA MICROPHONE ACTIONS ENTRIES CHOICE VALUE
  while true; do
    SHOWN=$(setting "$NAME" name)
    DEFAULT_USER=$(setting "$NAME" user)
    ACTIONS=(name user)
    ENTRIES=(""$'\t'"Shown as: ${SHOWN:-$NAME}" ""$'\t'"SSH user: ${DEFAULT_USER:-ask}")
    if [ "$OS" == "linux" ]; then
      CAMERA=$(setting "$NAME" camera)
      MICROPHONE=$(setting "$NAME" microphone)
      ACTIONS+=(camera microphone)
      ENTRIES+=(""$'\t'"Camera: ${CAMERA:-/dev/video0}" ""$'\t'"Microphone: ${MICROPHONE:-default}")
    fi
    CHOICE=$(MENU_STYLE=list rofi_menu "$NAME: settings" "Saved in ~/.config/tailscale-menu.json" "" "${ENTRIES[@]}") || return 0

    case "${ACTIONS[$CHOICE]}" in
      # only in this menu, on this machine. The name in the whole tailnet (and its DNS
      # name) is changed in the admin console: Machines, ..., Edit machine name
      name)
        VALUE=$(ask "Shown as" "The name of $NAME in this menu. Empty: its tailnet name" "$SHOWN" < /dev/null) || continue
        set_setting "$NAME" name "$VALUE"
        ;;
      user)
        VALUE=$({ echo "ask each time"; known_users; } | ask "SSH user" "The user on $NAME for SSH and the camera   ·   Ctrl+Enter: use what is typed") || continue
        [ "$VALUE" == "ask each time" ] && VALUE=""
        set_setting "$NAME" user "$VALUE"
        [ -n "$VALUE" ] && remember_user "$VALUE"
        ;;
      camera|microphone)
        VALUE=$(pick_device "$NAME" "$IP" "${ACTIONS[$CHOICE]}")
        [ -n "$VALUE" ] && set_setting "$NAME" "${ACTIONS[$CHOICE]}" "$VALUE"
        ;;
    esac
  done
}

# stream_camera NAME IP: the camera (and microphone) of the peer in mpv, through SSH. The
# remote ffmpeg is killed when the stream ends (mpv closed, Ctrl+C, connection dropped):
# ssh then closes its stdin, which it watches.
stream_camera() {
  local NAME=$1 IP=$2 REMOTE_USER CAMERA MICROPHONE FFMPEG REMOTE
  REMOTE_USER=$(peer_user "$NAME") || return
  CAMERA=$(setting "$NAME" camera)
  MICROPHONE=$(setting "$NAME" microphone)
  FFMPEG="ffmpeg -nostdin -loglevel error -f v4l2 -thread_queue_size 512 -framerate 15 -video_size 640x480 -i $(printf %q "${CAMERA:-/dev/video0}")"
  if [ "${MICROPHONE:-default}" != "off" ]; then
    FFMPEG+=" -f pulse -thread_queue_size 512 -i $(printf %q "${MICROPHONE:-default}") -c:a mp2 -b:a 128k -ar 44100"
  fi
  FFMPEG+=" -c:v mpeg1video -b:v 800k -f mpegts -"
  REMOTE="exec 3<&0; $FFMPEG </dev/null & p=\$!; (cat <&3 >/dev/null; kill \$p; sleep 1; kill -9 \$p) >/dev/null 2>&1 & wait \$p"
  # the status is the one of mpv: closing it is a success, nothing to play an error
  in_terminal "camera $NAME" bash -c 'ssh "$1" "$2" | mpv --no-input-terminal --profile=low-latency --no-cache --title="$3" -' \
    _ "$REMOTE_USER@$IP" "$REMOTE" "$NAME: camera"
}

peer_menu() {
  local NAME=$1 IP=$2 OS=$3 TAILSCALE_SSH=$4 OWNER=$5
  local SHOWN TAILSCALE_SSH_LABEL="Tailscale SSH" INFO
  SHOWN=$(setting "$NAME" name)
  [ "$TAILSCALE_SSH" == "true" ] || TAILSCALE_SSH_LABEL="Tailscale SSH (off)"
  INFO="$IP   ·   $OS   ·   $OWNER   ·   $(peer_state "$IP")"
  [ -n "$SHOWN" ] && INFO="$NAME   ·   $INFO"

  # what the peer can do: phones (iOS, android) have no SSH or RDP server, only Taildrop.
  # A Tailscale SSH server runs on linux and macOS, the camera command is for linux.
  local ACTIONS=() ENTRIES=()
  case "$OS" in
    linux|macOS|windows|freebsd|openbsd)
      ACTIONS+=(ssh)
      ENTRIES+=(""$'\t'"SSH")
      ;;
  esac
  case "$OS" in
    linux|macOS)
      ACTIONS+=(tailscale_ssh)
      ENTRIES+=(""$'\t'"$TAILSCALE_SSH_LABEL")
      ;;
  esac
  case "$OS" in
    linux|macOS|windows)
      ACTIONS+=(desktop)
      ENTRIES+=(""$'\t'"Remote desktop")
      ;;
  esac
  if [ "$OS" == "linux" ]; then
    ACTIONS+=(camera)
    ENTRIES+=(""$'\t'"Camera")
  fi
  if is_taildrop_target "$IP"; then
    ACTIONS+=(send)
    ENTRIES+=(""$'\t'"Send files")
  fi
  ACTIONS+=(copy_ip settings)
  ENTRIES+=(""$'\t'"Copy IP" ""$'\t'"Settings")

  local CHOICE REMOTE_USER
  CHOICE=$(rofi_menu "${SHOWN:-$NAME}" "$INFO" "" "${ENTRIES[@]}") || return

  # these need the peer connected, else they would fail after a timeout
  case "${ACTIONS[$CHOICE]}" in
    ssh|tailscale_ssh|desktop|camera|send) reachable "$NAME" "$IP" || return ;;
  esac

  case "${ACTIONS[$CHOICE]}" in

    # the peer's own SSH server (sshd): your keys or its password. By IP, the name
    # could be another machine of the local network.
    ssh)
      REMOTE_USER=$(peer_user "$NAME") || return
      in_terminal "ssh $NAME" ssh "$REMOTE_USER@$IP"
      ;;

    # the SSH server of the peer's tailscale: no keys, the tailnet identity and the
    # access controls decide. The peer must have it on (it then publishes host keys).
    tailscale_ssh)
      if [ "$TAILSCALE_SSH" != "true" ]; then
        notify "Tailscale SSH is off on $NAME. To turn it on, on $NAME:\nsudo tailscale set --ssh\nand an ssh rule in the access controls (admin console)" normal
        return
      fi
      REMOTE_USER=$(peer_user "$NAME") || return
      in_terminal "tailscale ssh $NAME" tailscale ssh "$REMOTE_USER@$NAME"
      ;;

    # Remmina asks for the user and the password, the peer needs an RDP server
    # (GNOME: Settings, System, Remote Desktop. Else xrdp)
    desktop)
      if ! command -v remmina >/dev/null 2>&1; then
        notify "Remote desktop needs Remmina:\nsudo apt install remmina remmina-plugin-rdp" critical
        return
      fi
      setsid -f remmina -c "rdp://$IP" >/dev/null 2>&1
      ;;

    # its camera and microphone (Settings), the peer needs ffmpeg and an SSH server
    camera)
      stream_camera "$NAME" "$IP"
      ;;

    # Taildrop: on a phone they land in the Tailscale app (iOS: Files, Tailscale)
    send)
      send_files "$NAME" "$IP"
      ;;

    copy_ip)
      copy "$IP"
      ;;

    settings)
      peer_settings "$NAME" "$IP" "$OS"
      peer_menu "$@"
      ;;

  esac
}

# #}

STATUS=$(tailscale status --json 2>/dev/null)
STATE=$(echo "$STATUS" | jq -r '.BackendState // "Unknown"')
MY_IP=$(echo "$STATUS" | jq -r '.Self.TailscaleIPs[0] // empty')
MY_NAME=$(echo "$STATUS" | jq -r '.Self.HostName // empty')
# peers by their tailnet name (the HostName of some devices is just 'localhost'). A phone
# gets its model: iphone182 is an iPhone18,2, iOS does not give the name of the device.
NAME_JQ='((.DNSName // "") | split(".")[0]) as $n | if $n == "" then .HostName else $n end'
EXIT_NODE=$(echo "$STATUS" | jq -r "[.Peer[]? | select(.ExitNode) | $NAME_JQ][0] // \"none\"")

if [ "$STATE" == "Running" ]; then
  TOGGLE=""$'\tDisconnect'
  TITLE="Tailscale: connected"
  MESSAGE="$MY_NAME   ·   $MY_IP   ·   exit node: $EXIT_NODE"
else
  TOGGLE=""$'\tConnect'
  TITLE="Tailscale: ${STATE,,}"
  MESSAGE="$MY_NAME"
fi

ACTIONS=(toggle exit_node peers receive copy_ip admin)
CHOICE=$(rofi_menu "$TITLE" "$MESSAGE" "" \
  "$TOGGLE" \
  ""$'\tExit node' \
  ""$'\tPeers' \
  ""$'\tReceived files' \
  ""$'\tCopy my IP' \
  ""$'\tAdmin console') || exit 0

case "${ACTIONS[$CHOICE]}" in

  toggle)
    if [ "$STATE" == "Running" ]; then
      run down && notify "Disconnected"
    else
      run up && notify "Connected"
    fi
    ;;

  exit_node)
    # peers offering to be an exit node, the current one is highlighted
    mapfile -t NODES < <(echo "$STATUS" | jq -r ".Peer[]? | select(.ExitNodeOption) | \"\\($NAME_JQ)\\t\\(.Online)\\t\\(.ExitNode)\\t\\(.TailscaleIPs[0])\"" | sort)
    ENTRIES=(""$'\tNone')
    ACTIVE=0
    for i in "${!NODES[@]}"; do
      IFS=$'\t' read -r NAME ONLINE CURRENT <<< "${NODES[$i]}"
      [ "$ONLINE" == "true" ] && ICON="" || ICON=""
      ENTRIES+=("$ICON"$'\t'"$NAME")
      [ "$CURRENT" == "true" ] && ACTIVE=$(( i + 1 ))
    done
    if [ "${#NODES[@]}" -eq 0 ]; then
      notify "No exit nodes available in your tailnet"
      exit 0
    fi
    PICK=$(rofi_menu "Exit node" "Traffic to the internet goes through the selected node" "$ACTIVE" "${ENTRIES[@]}") || exit 0
    if [ "$PICK" -eq 0 ]; then
      run set --exit-node= && notify "Exit node disabled"
    else
      IFS=$'\t' read -r NAME _ _ IP <<< "${NODES[$(( PICK - 1 ))]}"
      run set --exit-node="$IP" && notify "Using exit node $NAME"
    fi
    ;;

  peers)
    # online peers first, the picked one opens its menu. Fields: name, IP, online, OS,
    # Tailscale SSH on, yours, owner (its display name)
    mapfile -t PEERS < <(echo "$STATUS" | jq -r ". as \$s | .Peer[]? | [
        (if .Online then 0 else 1 end), ($NAME_JQ), .TailscaleIPs[0], .Online,
        (.OS | if . == null or . == \"\" then \"?\" else . end),
        ((.sshHostKeys // []) | length > 0),
        (.UserID == \$s.Self.UserID),
        (\$s.User[.UserID | tostring].DisplayName // \"?\")
      ] | @tsv" | sort | cut -f2-)
    if [ "${#PEERS[@]}" -eq 0 ]; then
      notify "No peers in your tailnet"
      exit 0
    fi
    ENTRIES=()
    for PEER in "${PEERS[@]}"; do
      IFS=$'\t' read -r NAME IP ONLINE OS _ MINE OWNER <<< "$PEER"
      LABEL=$(setting "$NAME" name)
      LABEL=${LABEL:-$NAME}
      # the owner of the devices of others, and of the phones (named after their model)
      PHONE=false
      [ "$OS" == "iOS" ] || [ "$OS" == "android" ] && PHONE=true
      [ "$MINE" != "true" ] || [ "$PHONE" == "true" ] && LABEL+="   ·   ${OWNER%% *}"
      if [ "$ONLINE" != "true" ]; then
        ICON=""
      elif [ "$PHONE" == "true" ]; then
        ICON=""
      else
        ICON=""
      fi
      ENTRIES+=("$ICON"$'\t'"$LABEL")
    done
    PICK=$(MENU_STYLE=list rofi_menu "Peers" "Select a peer: SSH, remote desktop, camera, send files, settings" "" "${ENTRIES[@]}") || exit 0
    IFS=$'\t' read -r NAME IP _ OS TAILSCALE_SSH _ OWNER <<< "${PEERS[$PICK]}"
    peer_menu "$NAME" "$IP" "$OS" "$TAILSCALE_SSH" "$OWNER"
    ;;

  # the files sent to this machine with Taildrop wait in the tailscale inbox until moved
  receive)
    DIR=$(xdg-user-dir DOWNLOAD 2>/dev/null)
    DIR=${DIR:-$HOME/Downloads}
    if OUT=$(tailscale file get --verbose --conflict=rename "$DIR" 2>&1); then
      if [[ "$OUT" == *"moved 0/0"* ]]; then
        notify "No received files waiting"
      else
        notify "Received files are in $DIR\n$OUT" normal
        xdg-open "$DIR" >/dev/null 2>&1 &
      fi
    else
      notify "$OUT" critical
    fi
    ;;

  copy_ip)
    [ -n "$MY_IP" ] && copy "$MY_IP" || notify "No Tailscale IP, are you connected?"
    ;;

  admin)
    xdg-open "https://login.tailscale.com/admin/machines" >/dev/null 2>&1 &
    ;;

esac

refresh_bar
