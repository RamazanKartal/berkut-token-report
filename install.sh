#!/bin/sh
# Installs or updates Berkut Token Report for the signed-in macOS user. No administrator rights are needed.
#
#   curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh | sh
#
# What it does, in this order:
#   1. Looks for uv and Python 3.14. If one is missing, it says how it would install it and asks first.
#   2. Downloads the source of one fixed release (the tag in `archive` below) from GitHub into a temporary
#      folder. Run as a file inside a clone, it uses the clone.
#   3. Runs the program's own `install`: a private runtime in ~/.berkut-token-report and a launchd job for this user.
#   4. Reads your records for the first time, opens the dashboard and deletes the temporary folder.
#
# Options (with the command above: ... | sh -s -- --no-open):
#   --no-open        do not open the dashboard at the end
#   --archive URL    download the source (.tar.gz) from another address
#   --help           show this text
#
# Everything is inside functions and starts in the last line, so a download that was cut off runs nothing.

archive='https://github.com/RamazanKartal/berkut-token-report/archive/refs/tags/v1.0.0b3.tar.gz'
temp=''
script=$0 # inside a function zsh has the name of the function there

say() { printf '%s\n' "$*"; }
die() {
    printf 'Not installed: %s\n' "$*" >&2
    exit 1
}
clean_up() { if [ -n "$temp" ]; then rm -rf "$temp"; fi; }

usage() {
    say 'Installs or updates Berkut Token Report for the signed-in macOS user.'
    say '  --no-open        do not open the dashboard at the end'
    say '  --archive URL    download the source (.tar.gz) from another address'
}

# ask "what is missing" "how it would be installed": ends the script unless the user agrees.
# With `curl | sh` the standard input is this script, so the answer comes from the terminal itself.
ask() {
    if ! (: </dev/tty) 2>/dev/null; then
        die "$1 is missing, and there is no terminal to ask you in. Install it first ($2), then run this again."
    fi
    printf '%s is missing. Install it now with: %s ? [Y/n] ' "$1" "$2" >/dev/tty
    answer=n # no answer at all (the terminal was closed) is not a yes
    IFS= read -r answer </dev/tty || answer=n
    case $answer in
    '' | [Yy]*) ;;
    *) die "$1 is needed." ;;
    esac
}

# A program installed a moment ago, or by another tool, may not be in this window's PATH.
search_usual_folders() {
    for folder in "$HOME/.local/bin" "$HOME/.cargo/bin" /opt/homebrew/bin /usr/local/bin; do
        case ":$PATH:" in
        *":$folder:"*) ;;
        *) if [ -d "$folder" ]; then PATH="$PATH:$folder"; fi ;;
        esac
    done
    export PATH
}

has() { command -v "$1" >/dev/null 2>&1; }
has_python() { uv python find --no-project --system 3.14 >/dev/null 2>&1; }

install_uv() {
    if has brew; then
        ask 'uv' 'brew install uv'
        brew install uv </dev/null || die 'Homebrew could not install uv. The reason is in the lines above.'
    else
        ask 'uv' "the installer from https://astral.sh/uv, into $HOME/.local/bin"
        curl -fsSL --proto '=https' https://astral.sh/uv/install.sh -o "$temp/uv-install.sh" ||
            die 'the uv installer could not be downloaded.'
        UV_NO_MODIFY_PATH=1 sh "$temp/uv-install.sh" </dev/null || die 'uv could not be installed. The reason is in the lines above.'
    fi
    search_usual_folders
    hash -r
    has uv || die 'uv was still not found. Open a new terminal window and repeat the command.'
}

install_python() {
    if has brew; then
        ask 'Python 3.14' 'brew install python@3.14'
        brew install python@3.14 </dev/null || die 'Homebrew could not install Python 3.14. The reason is in the lines above.'
    else
        ask 'Python 3.14' 'uv python install 3.14 (into your home folder)'
        UV_PYTHON_DOWNLOADS=manual uv python install 3.14 </dev/null || die 'Python 3.14 could not be installed. The reason is in the lines above.'
    fi
    has_python || die 'Python 3.14 was still not found. Open a new terminal window and repeat the command.'
}

# Sets $source: the clone this file lies in, or a fresh download.
find_source() {
    source=''
    if [ -z "$chosen" ]; then
        case $script in
        install.sh | */install.sh)
            here=$(CDPATH='' cd -- "$(dirname -- "$script")" && pwd -P) || here=''
            if [ -f "$here/uv.lock" ] && [ -f "$here/src/berkut_token_report/__init__.py" ]; then source=$here; fi
            ;;
        esac
    fi
    if [ -n "$source" ]; then return; fi
    say "Downloading $archive ..."
    curl -fsSL --url "$archive" -o "$temp/source.tar.gz" </dev/null || die 'the source could not be downloaded.'
    mkdir "$temp/s" || die 'the temporary folder cannot be written.'
    tar -xzf "$temp/source.tar.gz" -C "$temp/s" || die 'the download is not complete, or not a .tar.gz archive.'
    for lock in "$temp"/s/uv.lock "$temp"/s/*/uv.lock; do
        if [ -f "$lock" ]; then
            source=$(dirname -- "$lock")
            return
        fi
    done
    die 'the download does not contain the program.'
}

first_read() {
    say 'Reading your records. The first time can take a few minutes ...'
    tries=0
    while :; do
        "$launcher" collect </dev/null >/dev/null 2>"$temp/collect.txt"
        code=$?
        # 3: the background task is already reading them
        if [ "$code" -ne 3 ] || [ "$tries" -ge 120 ]; then break; fi
        tries=$((tries + 1))
        sleep 5
    done
    case $code in
    0 | 1 | 4) ;;
    *)
        cat "$temp/collect.txt" >&2
        say "The program is installed, but the records could not be read (code $code). Run: '$launcher' doctor" >&2
        exit 1
        ;;
    esac
}

main() {
    open=1
    chosen=''
    while [ $# -gt 0 ]; do
        case $1 in
        --no-open) open='' ;;
        --archive)
            [ $# -ge 2 ] && [ -n "$2" ] || die '--archive needs an address.'
            archive=$2
            chosen=1
            shift
            ;;
        --help | -h)
            usage
            exit 0
            ;;
        *) die "unknown option: $1" ;;
        esac
        shift
    done

    [ "$(uname -s)" = Darwin ] || die 'this installer is for macOS. For Windows there is install.ps1.'
    [ "$(id -u)" -ne 0 ] || die 'run it as yourself, without sudo: it installs only for your own account.'

    trap clean_up EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM HUP
    temp=$(mktemp -d "${TMPDIR:-/tmp}/berkut-token-report.XXXXXX") || die 'no temporary folder could be made.'

    UV_PYTHON_DOWNLOADS=never # uv must not fetch another Python without asking
    export UV_PYTHON_DOWNLOADS
    say 'Berkut Token Report: checking uv and Python 3.14 ...'
    search_usual_folders
    has uv || install_uv
    has_python || install_python

    find_source
    data=${BERKUT_TOKEN_REPORT_HOME:-$HOME/.berkut-token-report}
    case $data in
    /*) ;;
    *) die 'BERKUT_TOKEN_REPORT_HOME must be a full path.' ;;
    esac
    launcher=$data/berkut-token-report

    say 'Installing (about a minute) ...'
    : >"$temp/started"
    UV_PROJECT_ENVIRONMENT=$temp/venv uv run --quiet --project "$source" --locked --no-dev --python 3.14 \
        python -P -m berkut_token_report install </dev/null
    code=$?
    # `install` also ends with an error when only the scan after an update failed. A finished runtime tells the two apart.
    ready=$(find "$data/" -maxdepth 2 -path '*/runtime-*/READY' -newer "$temp/started" 2>/dev/null)
    if [ -z "$ready" ]; then
        if [ -f "$data/install.pending" ]; then
            die "the install failed (code $code), and the earlier version was not put back. Run this command again."
        fi
        die "the install failed (code $code). The reason is in the lines above. An earlier version, if there is one, stays in use."
    fi
    first_read

    say ''
    say 'Installed. Your usage is counted every 5 minutes. Open the dashboard with:'
    say "  '$launcher' open"
    say 'To update, run the same install command again. To remove the background task:'
    say "  '$launcher' uninstall"
    if [ -n "$open" ]; then
        "$launcher" open </dev/null || say "The dashboard could not be opened. It is this file: $data/report.html" >&2
    fi
}

main "$@"
