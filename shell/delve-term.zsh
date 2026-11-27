# Delve terminal hook (T6, D-60): tells the backend about the commands of this shell that
# run for a while, and that they ended - the phone is told when a long one is done, and
# the apps list what is running.
#
#   # the last line of ~/.zshrc:
#   [[ -r /usr/local/share/delve/delve-term.zsh ]] && source /usr/local/share/delve/delve-term.zsh
#
# Every interactive zsh that sources this takes part: in tmux or not, on the desktop or
# over SSH. What it does, per command:
#
#   * nothing at all for a command that ends within DELVE_TERM_FLOOR_S seconds (10): one
#     waiting subshell is started and killed, no program runs;
#   * after that, `delve-term running` in the background, again every minute (a heartbeat);
#   * at the end, `delve-term done` with the exit code and the duration, in the background.
#
# The backend decides what becomes a notification (its settings; nothing for a command
# stopped with Ctrl+C or put to sleep with Ctrl+Z). The command's text is sent as typed,
# except when typed with a leading space - as with the history, that one stays here.
#
# The command gets DELVE_JOB in its environment: `delve-progress 37/120` uses it.
#
# Programs one sits in front of are not reported (editors, pagers, monitors, ssh, tmux,
# shells and REPLs without arguments, `git log` and the like, anything following a log).
# More of them, before or after sourcing - each is the start of a command line:
#
#   DELVE_TERM_IGNORE+=("flutter run" "npm run dev")
#
# Off in one shell: `DELVE_TERM_OFF=1` (back on: `unset DELVE_TERM_OFF`).

[[ -o interactive ]] || return 0
(( ${+functions[_delve_term_preexec]} )) && return 0
zmodload zsh/datetime zsh/zselect 2>/dev/null || return 0
autoload -Uz add-zsh-hook || return 0

typeset -g _delve_term_bin=${DELVE_TERM_BIN:-/usr/local/lib/delve/delve-term}
[[ -x $_delve_term_bin ]] || return 0

typeset -gi _delve_term_floor=${DELVE_TERM_FLOOR_S:-10}
typeset -gi _delve_term_beat=${DELVE_TERM_BEAT_S:-60}
typeset -gi _delve_term_n=0 _delve_term_watch=0
typeset -g _delve_term_id= _delve_term_text=
typeset -gF _delve_term_start=0
typeset -ga DELVE_TERM_IGNORE

# sat in front of: never reported, whatever their arguments
typeset -ga _delve_term_tui=(
  vim nvim vi view nano micro emacs hx helix kak
  less more most man info
  htop btop top nvtop atop iotop iftop nethogs glances watch
  ssh mosh telnet sftp ftp tmux screen zellij
  lazygit lazydocker tig gitui yazi ranger nnn lf mc fzf
  opencode claude hermes aider codex
  fg bg
  "git log" "git diff" "git show" "git blame" "git commit" "git rebase" "git reflog"
  "git add -p" "git add -i" "git stash show" "git mergetool" "git difftool"
  "systemctl status" "journalctl -f" "docker attach" "docker exec" "kubectl exec"
)
# a shell or a REPL when called without arguments
typeset -ga _delve_term_bare=(
  python python3 ipython bpython node deno bun irb pry lua ghci
  psql sqlite3 mysql mariadb redis-cli mongosh
  zsh bash sh fish dash su
)
# following a log when one of these flags is there
typeset -ga _delve_term_follow=(tail journalctl dmesg docker podman kubectl stern)
# words before the command itself; sudo's and doas' options that take a value
typeset -ga _delve_term_prefix=(sudo doas command builtin exec noglob nocorrect time nice nohup env stdbuf)
typeset -ga _delve_term_optarg=(-u -g -C -D -h -p -R -T -U -r -t)

# 0: not to be reported. $1: the command line with aliases expanded. A line of several
# commands (`a; b`, `a | b`, `a && b`) is not reported when any of them is one of these:
# `git diff | less` is sat in front of as much as `less`.
_delve_term_skip() {
  emulate -L zsh
  setopt extendedglob
  local -a words part
  words=(${(z)1})
  local w
  for w in $words ';'; do
    if [[ $w == (\;|\||\&\&|\|\||\&|\|\&) ]]; then
      (( $#part )) && _delve_term_skip_one $part && return 0
      part=()
    else
      part+=($w)
    fi
  done
  return 1
}

# 0: this one command (its words) is not to be reported.
_delve_term_skip_one() {
  emulate -L zsh
  setopt extendedglob
  local -a words
  words=("$@")
  local -i sudo=0 was_sudo=0
  # without what stands before the program
  while (( $#words )); do
    case $words[1] in
      [A-Za-z_][A-Za-z0-9_]#=*) shift words ;;
      sudo|doas) sudo=1 was_sudo=1; shift words ;;
      -*)
        (( sudo )) || break
        if (( ${_delve_term_optarg[(Ie)$words[1]]} )); then
          shift words; (( $#words )) && shift words
        else
          shift words
        fi ;;
      *) (( ${_delve_term_prefix[(Ie)$words[1]]} )) || break; sudo=0; shift words ;;
    esac
  done
  # `sudo -i`, `sudo -s`: a shell; assignments alone: nothing runs
  if (( ! $#words )); then
    (( was_sudo )) && return 0
    return 1
  fi
  local prog=${words[1]:t} line
  words[1]=$prog
  line="${words[*]}"
  local entry
  for entry in $_delve_term_tui $DELVE_TERM_IGNORE; do
    [[ $line == $entry || $line == "$entry "* ]] && return 0
  done
  (( $#words == 1 && ${_delve_term_bare[(Ie)$prog]} )) && return 0
  if (( ${_delve_term_follow[(Ie)$prog]} )); then
    [[ " $line " == *" --follow"* || " $line " == *" -w "* ||
       " $line " == *" -"[a-zA-Z]#[fF][a-zA-Z]#" "* ]] && return 0
  fi
  return 1
}

# The arguments that say where this shell is; `reply` gets them.
_delve_term_place() {
  emulate -L zsh
  reply=("--tty=${TTY#/dev/}" "--cwd=${(D)PWD}")
  if [[ -n $TMUX && -n $TMUX_PANE ]]; then
    local at
    at=$(command tmux display-message -p -t "$TMUX_PANE" '#{session_name}	#{window_index}' 2>/dev/null)
    reply+=("--terminal=tmux")
    [[ -n $at ]] && reply+=("--session=${at%%	*}" "--window=${at##*	}")
  elif [[ -n $SSH_CONNECTION ]]; then
    reply+=("--terminal=ssh")
  elif [[ -n $KITTY_WINDOW_ID ]]; then
    reply+=("--terminal=kitty")
  elif [[ -n $TERM_PROGRAM ]]; then
    reply+=("--terminal=$TERM_PROGRAM")
  else
    reply+=("--terminal=${TERM#xterm-}")
  fi
  [[ -n $_delve_term_text ]] && reply+=("--command=$_delve_term_text")
  return 0
}

_delve_term_preexec() {
  emulate -L zsh
  _delve_term_id=
  [[ -z $DELVE_TERM_OFF ]] || return 0
  local line=${2:-$1}
  [[ -n ${line//[[:space:]]/} ]] || return 0
  _delve_term_skip "$line" && return 0
  (( ++_delve_term_n ))
  _delve_term_id="$$-$EPOCHSECONDS-$_delve_term_n"
  _delve_term_start=$EPOCHREALTIME
  # as typed; a leading space keeps it here (as HIST_IGNORE_SPACE keeps it out of the history)
  _delve_term_text=$1
  [[ $1 == [[:space:]]* ]] && _delve_term_text=
  export DELVE_JOB=$_delve_term_id
  # One subshell that only waits until the floor is reached; killed in precmd for the
  # commands that end sooner. Not a job of this shell: no "[1] 1234", no "done" line.
  setopt nomonitor nonotify
  {
    trap '' INT QUIT
    zselect -t $(( _delve_term_floor * 100 ))
    while kill -0 $$ 2>/dev/null; do
      _delve_term_place
      "$_delve_term_bin" running "--id=$_delve_term_id" "--started=$_delve_term_start" "$reply[@]"
      zselect -t $(( _delve_term_beat * 100 ))
    done
  } </dev/null >/dev/null 2>&1 &!
  _delve_term_watch=$!
  return 0
}

_delve_term_precmd() {
  local -i code=$?
  emulate -L zsh
  [[ -n $_delve_term_id ]] || return 0
  local id=$_delve_term_id
  _delve_term_id=
  unset DELVE_JOB
  if (( _delve_term_watch )); then
    kill $_delve_term_watch 2>/dev/null
    _delve_term_watch=0
  fi
  local -F took=$(( EPOCHREALTIME - _delve_term_start ))
  (( took >= _delve_term_floor )) || return 0
  setopt nomonitor nonotify
  _delve_term_place
  "$_delve_term_bin" done "--id=$id" "--started=$_delve_term_start" "--exit=$code" \
    "--duration=$took" "$reply[@]" </dev/null >/dev/null 2>&1 &!
  return 0
}

add-zsh-hook preexec _delve_term_preexec
add-zsh-hook precmd _delve_term_precmd
