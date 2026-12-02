# laptop-pet hook: tells Mochi when a command that took 10 s or more finishes
if [[ $- == *i* ]] && [[ -z ${__pet_hooked:-} ]]; then
  __pet_hooked=1
  __pet_pre() {
    [[ -n ${__pet_armed:-} ]] || return
    unset __pet_armed; __pet_start=$SECONDS; __pet_cmd=$BASH_COMMAND
    local h; h=$(HISTTIMEFORMAT= builtin history 1 2>/dev/null)
    [[ $h =~ ^\ *[0-9]+\*?\ +(.*)$ ]] && __pet_cmd=${BASH_REMATCH[1]}
  }
  __pet_post() {
    local code=$? f="${XDG_RUNTIME_DIR:-/tmp}/laptop-pet/events"
    if [[ -n ${__pet_start:-} ]] && (( SECONDS - __pet_start >= 10 )) && [[ -d ${f%/*} ]]; then
      printf 'done %s %s %s\n' "$code" "$((SECONDS - __pet_start))" "${__pet_cmd:0:80}" >> "$f"
    fi
    unset __pet_start
    return $code
  }
  __pet_arm() { __pet_armed=1; }
  trap '__pet_pre' DEBUG
  PROMPT_COMMAND="__pet_post${PROMPT_COMMAND:+; $PROMPT_COMMAND}; __pet_arm"
fi
