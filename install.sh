#!/usr/bin/env bash
# Installs the insideman for every interactive Claude Code session of this user on this machine. Safe to run again.
#
#   ./install.sh               install, or repair the settings entry after the repository moved
#   ./install.sh --uninstall   remove the settings entry (the insideman's records in ~/.claude/insideman stay)
#
# What it does:
#   1. checks that claude and python3 are on PATH (python3 runs the bridge and the notes server)
#   2. Linux: bubblewrap and socat, which Claude Code's sandbox needs to confine the insideman's Bash, installed
#      with the system package manager when root or passwordless sudo is available. Where Ubuntu's AppArmor
#      restriction denies bwrap user namespaces, an AppArmor profile for the bwrap binary is added
#      (/etc/apparmor.d/bwrap, as Ubuntu does for flatpak). Without a working sandbox the insideman runs without Bash.
#   3. adds this repository's plugin/ folder to CLAUDE_CODE_PLUGIN_DIRS in the env block of
#      ~/.claude/settings.json ($CLAUDE_CONFIG_DIR/settings.json when set), keeping every other setting and any
#      other folder already listed there
#   4. validates the plugin with `claude plugin validate`
# New sessions get the insideman; sessions already running do not.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PLUGIN=$HERE/plugin
CONFIG_DIR=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
SETTINGS=$CONFIG_DIR/settings.json
UNINSTALL=0
for a in "$@"; do
  case $a in
    --uninstall) UNINSTALL=1 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done

# settings.json: add or remove our folder in env.CLAUDE_CODE_PLUGIN_DIRS, written atomically; a file that is not
# valid JSON is left alone
edit_settings() {
  python3 - "$SETTINGS" "$PLUGIN" "$1" <<'EOF'
import json, os, sys, tempfile
path, plugin, action = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path, encoding="utf-8") as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}
except ValueError as e:
    sys.exit(f"settings: {path} is not valid JSON ({e}); left alone. Fix it and run again.")
if not isinstance(settings, dict):
    sys.exit(f"settings: {path} does not hold a JSON object; left alone.")
env = settings.setdefault("env", {})
dirs = [d for d in str(env.get("CLAUDE_CODE_PLUGIN_DIRS", "")).split(os.pathsep) if d]
norm = lambda d: os.path.realpath(os.path.expanduser(d))
def is_insideman(d):  # this folder, or another copy of the insideman plugin (two would both load)
    if norm(d) == norm(plugin):
        return True
    try:
        with open(os.path.join(norm(d), ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            return json.load(f).get("name") == "insideman"
    except (OSError, ValueError):
        return False
ours = [d for d in dirs if is_insideman(d)]
if action == "add":
    if [norm(d) for d in ours] == [norm(plugin)]:
        print(f"settings: {plugin} already in CLAUDE_CODE_PLUGIN_DIRS ({path})")
        sys.exit(0)
    dirs = [d for d in dirs if d not in ours] + [plugin]  # an old copy elsewhere is replaced by this one
    env["CLAUDE_CODE_PLUGIN_DIRS"] = os.pathsep.join(dirs)
    print(f"settings: CLAUDE_CODE_PLUGIN_DIRS = {env['CLAUDE_CODE_PLUGIN_DIRS']} ({path})")
else:
    if not ours:
        print(f"settings: the insideman is not in CLAUDE_CODE_PLUGIN_DIRS ({path})")
        sys.exit(0)
    dirs = [d for d in dirs if d not in ours]
    if dirs:
        env["CLAUDE_CODE_PLUGIN_DIRS"] = os.pathsep.join(dirs)
    else:
        env.pop("CLAUDE_CODE_PLUGIN_DIRS", None)
    if not env:
        settings.pop("env", None)
    print(f"settings: removed {', '.join(ours)} from CLAUDE_CODE_PLUGIN_DIRS ({path})")
os.makedirs(os.path.dirname(path), exist_ok=True)
mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".settings.json.")
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(settings, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.chmod(tmp, mode)
os.replace(tmp, path)
EOF
}

if [ $UNINSTALL = 1 ]; then
  command -v python3 >/dev/null || { echo "python3 is needed to edit $SETTINGS"; exit 1; }
  edit_settings remove
  echo "Done. New sessions start without the insideman."
  exit 0
fi

# 1. what the insideman needs to run
missing=0
for c in claude python3; do
  command -v $c >/dev/null || { echo "$c: NOT FOUND on PATH"; missing=1; }
done
[ $missing = 0 ] || { echo "Install the missing commands and run this again."; exit 1; }
echo "claude: $(claude --version 2>/dev/null | head -1) (the insideman was built and tested on 2.1.330)"
echo "python3: $(python3 --version 2>&1)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11 or later is needed (the Codex insideman reads your Codex config with tomllib)."; exit 1; }
# the records (session transcripts' activity, the insideman's settings) are the user's alone
records="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/insideman"
mkdir -p "$records" && chmod 700 "$records"

# 2. the sandbox for the insideman's Bash (macOS uses Seatbelt, built in)
if [ "$(uname -s)" = Linux ]; then
  if [ "$(id -u)" = 0 ]; then sudo=""
  elif command -v sudo >/dev/null && sudo -n true 2>/dev/null; then sudo="sudo -n"
  else sudo=none; fi
  pkg_install() {  # pkg_install <package>: 0 when installed
    [ "$sudo" != none ] || return 1
    if command -v apt-get >/dev/null; then
      # a fresh machine may have no package lists yet
      { $sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$1" ||
        { $sudo apt-get update -qq && $sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$1"; }; } >/dev/null 2>&1
    elif command -v dnf >/dev/null; then $sudo dnf install -y -q "$1" >/dev/null 2>&1
    elif command -v yum >/dev/null; then $sudo yum install -y -q "$1" >/dev/null 2>&1
    else return 1; fi
  }
  for p in bubblewrap:bwrap socat:socat; do
    pkg=${p%%:*} cmd=${p##*:}
    if command -v "$cmd" >/dev/null; then echo "$pkg: present"
    elif pkg_install "$pkg" && command -v "$cmd" >/dev/null; then echo "$pkg: installed"
    else echo "$pkg: NOT INSTALLED (needs root or passwordless sudo and apt-get/dnf/yum)"; fi
  done
  # Ubuntu >= 23.10 (kernel.apparmor_restrict_unprivileged_userns=1) lets bwrap start but denies it user
  # namespaces, so every sandboxed command fails. The fix is the exemption Ubuntu ships for flatpak: an unconfined
  # AppArmor profile with `userns` for the bwrap binary only. Every step is guarded: a failure prints a note.
  bwrap_ok() { bwrap --ro-bind / / --dev /dev --unshare-user --unshare-net true 2>/dev/null; }
  if command -v bwrap >/dev/null && ! bwrap_ok; then
    bw=$(readlink -f "$(command -v bwrap)" 2>/dev/null || true)
    prof=/etc/apparmor.d/bwrap
    restrict=$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)
    note=""
    if [ "$restrict" != 1 ]; then note="not the AppArmor userns restriction (container seccomp or a kernel setting?)"
    elif [ -e "$prof" ] || [ -L "$prof" ]; then note="$prof already exists and is left alone; check it"
    elif [ "$sudo" = none ]; then note="adding an AppArmor profile needs root or passwordless sudo"
    elif ! command -v apparmor_parser >/dev/null || [ ! -d /etc/apparmor.d ]; then note="no apparmor_parser or /etc/apparmor.d"
    elif ! (LC_ALL=C; [[ "$bw" == /* && "$bw" != *[!A-Za-z0-9._/+-]* ]]); then
      note="bwrap path '$bw' has characters this script will not put in a profile"
    else
      tmp="" staged=""
      if ! tmp=$(mktemp 2>/dev/null) || ! printf 'abi <abi/4.0>,\ninclude <tunables/global>\n\nprofile bwrap %s flags=(unconfined) {\n  userns,\n\n  # Site-specific additions and overrides. See local/README for details.\n  include if exists <local/bwrap>\n}\n' "$bw" > "$tmp" 2>/dev/null; then
        note="could not write a temporary file"
      elif ! apparmor_parser -Q -K "$tmp" >/dev/null 2>&1; then note="the generated profile does not parse"
      elif ! staged=$($sudo mktemp -p /etc/apparmor.d .bwrap.install.XXXXXX 2>/dev/null) \
           || ! $sudo install -m 0644 -T "$tmp" "$staged" 2>/dev/null || ! $sudo mv -n -T "$staged" "$prof" 2>/dev/null \
           || [ -e "$staged" ]; then
        note="could not install $prof"
      elif ! $sudo apparmor_parser -r "$prof" >/dev/null 2>&1; then
        $sudo rm -f "$prof" 2>/dev/null || true; note="apparmor_parser could not load the profile (removed it again)"
      fi
      [ -n "$staged" ] && { $sudo rm -f "$staged" 2>/dev/null || true; }
      [ -n "$tmp" ] && { rm -f "$tmp" 2>/dev/null || true; }
    fi
    [ -n "$note" ] && echo "bubblewrap: $note"
  fi
  if command -v bwrap >/dev/null && command -v socat >/dev/null && bwrap_ok; then
    echo "sandbox: OK (the insideman's Bash runs confined to its own folder)"
  else
    echo "sandbox: NOT WORKING -- the Claude insideman runs without Bash (it can still read files and search), and the Codex and Antigravity insidemen cannot run (set INSIDEMAN_BACKENDS=claude)"
  fi
fi

# 3. every new session loads the plugin
edit_settings add

# 4. the plugin as the engine reads it
if claude plugin validate "$PLUGIN" >/dev/null 2>&1; then echo "plugin: valid"
else echo "plugin: claude plugin validate $PLUGIN FAILED:"; claude plugin validate "$PLUGIN" 2>&1 | tail -5; exit 1; fi

cat <<EOF
Done. In a new interactive session, /insideman shows its status; /insideman help lists the commands.
The insideman starts with the session's first activity and keeps its records in $CONFIG_DIR/insideman.
Update later with: git -C "$HERE" pull
EOF
