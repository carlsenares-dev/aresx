# Runs an aresx script (the first argument, then its own arguments) on the first python3 on PATH that no active
# environment supplies. aresx runs outside its jobs' sandboxes, and a job may write to a virtual environment in its
# folder, where a planted interpreter or .pth file would run here. The agents still get PATH and VIRTUAL_ENV as they are.
# PATH can begin with that environment, so apart from the Python only shell builtins and absolute paths run here.

aresx_environment() { # whether an environment supplies this folder, or it is relative to where this happens to run
    case $1 in
        "$PWD"/*) return 0 ;; # also for an environment that sets no VIRTUAL_ENV, such as conda's
        /*) [ -e "$1/../pyvenv.cfg" ] || { [ -n "$VIRTUAL_ENV" ] && [ "$1" -ef "$VIRTUAL_ENV/bin" ]; } ;;
        *) return 0 ;;
    esac
}

aresx_works() { # a python3 behind an environment can be too old, or macOS's stand-in without the developer tools
    [ "$1" != /usr/bin ] || [ ! -x /usr/bin/xcode-select ] || /usr/bin/xcode-select -p || return
    "$1/python3" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))'
}

aresx_find() {
    set -f
    IFS=:
    skipped=
    for dir in $PATH; do
        [ -f "$dir/python3" ] && [ -x "$dir/python3" ] || continue
        if aresx_environment "$dir"; then
            skipped=1
        elif [ -z "$skipped" ] || aresx_works "$dir" </dev/null >/dev/null 2>&1; then
            printf '%s\n' "$dir/python3"
            return
        fi
    done
}

aresx_python=$(aresx_find)
# If only an environment has a Python, that one runs. -E and -s leave out PYTHONPATH and the user's own packages.
exec "${aresx_python:-python3}" -E -s "$@"
