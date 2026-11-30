#!/bin/zsh
# usage: runlock.sh LIMIT_MB LOG cmd...  — guard.sh, but only one model-loading run at a time on this machine.
# Waits for the lock (a directory: mkdir is atomic), runs, always releases.
lock=/tmp/kb-model-run.lock
until mkdir $lock 2>/dev/null; do perl -e 'select(undef,undef,undef,5)'; done
trap 'rmdir $lock 2>/dev/null' EXIT INT TERM
${0:a:h}/guard.sh "$@"
