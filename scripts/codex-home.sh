#!/usr/bin/env bash
# codex-home.sh — build $CODEX_HOME as ~/.codex minus its per-person layers.
#
# Codex adds $CODEX_HOME/AGENTS.override.md (else AGENTS.md) to every session
# and lists every skill under $CODEX_HOME/skills/, with no setting to skip
# either. On a login several people share, both are everyone's. Point the
# board's sessions at another CODEX_HOME (e.g. in .env.local.<host>) whose
# entries all link back into ~/.codex (login, sessions, config, state
# databases), except those files, skills/ (Codex fills its own .system/ in) and
# ipc/: a shared daemon would load ~/.codex's layers again.
#
# Idempotent. Re-run after a Codex upgrade: an entry Codex created since then
# exists only in $CODEX_HOME, and is reported rather than moved.
set -eu
src="$HOME/.codex"
dst="${CODEX_HOME:?set CODEX_HOME to the directory to build}"
if [ "$(realpath -m "$dst")" = "$(realpath -m "$src")" ]; then
    echo "CODEX_HOME is ~/.codex itself" >&2
    exit 1
fi
mkdir -p "$dst"
own=" AGENTS.md AGENTS.override.md skills ipc "
status=0
for p in "$src"/* "$src"/.[!.]*; do
    [ -e "$p" ] || continue
    n="${p##*/}"
    case "$own" in *" $n "*) continue ;; esac
    [ -e "$dst/$n" ] || [ -L "$dst/$n" ] || ln -s "$p" "$dst/$n"
done
for t in "$dst"/* "$dst"/.[!.]*; do
    [ -e "$t" ] || [ -L "$t" ] || continue
    n="${t##*/}"
    if [ -L "$t" ] && [ ! -e "$t" ]; then
        rm "$t"                                   # gone from ~/.codex
    elif [ ! -L "$t" ]; then
        case "$own" in
            *" $n "*) ;;
            *) echo "only in $dst, not shared with ~/.codex: $n" >&2; status=1 ;;
        esac
    fi
done
exit "$status"
