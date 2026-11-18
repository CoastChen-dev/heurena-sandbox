#!/bin/sh
# Install heurena-sandbox system-wide.
#
#     sudo ./install.sh
#
# Copies the package to the interpreter's site directory and the command to
# /usr/local/bin. Nothing else: the token file, the lock, the temp root and
# the cgroup tree are all created on first use by the sandbox itself.
#
# Idempotent. Run it again after editing anything under src/.
#
#   HEURENA_PREFIX   override the site directory (default: sysconfig purelib)
#
# **Why this and not pip.** This host has no pip, and Python is marked
# EXTERNALLY-MANAGED (PEP 668), so `pip install` would mean installing pip
# first and then passing --break-system-packages. The unisolate repository
# solved the same problem the same way; two packages with one install
# convention is one thing to understand instead of two.
#
# **What is different from unisolate's installer.** unisolate refuses to
# install onto /mnt because it reads its shim from the installed copy on every
# spawn (89 ms vs 22 ms on 9p). heurena-sandbox has no such hot path -- it
# writes one small file per evaluation and no more -- so there is no 9p check
# here. Do not copy that check over "for consistency": it would reject a
# deployment that is fine and there would be no symptom to explain why.

set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON=${PYTHON:-python3}

say() { printf '%s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

say "heurena-sandbox installer"
say "=========================="

# --- 1. preconditions ------------------------------------------------------

[ "$(id -u)" -eq 0 ] || die "must run as root:  sudo $0"

command -v "$PYTHON" >/dev/null 2>&1 || die "$PYTHON not found"

if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'; then
    die "$PYTHON is $("$PYTHON" -V 2>&1); heurena-sandbox needs 3.10 or newer"
fi

[ -f "$REPO/src/heurena_sandbox/__init__.py" ] \
    || die "does not look like the heurena-sandbox repo: $REPO/src/heurena_sandbox missing"

[ -f "$REPO/bin/heurena-sandbox" ] \
    || die "missing $REPO/bin/heurena-sandbox"

# The sandbox runs judges as root and hands players to unisolate. Without it
# nothing works, and the failure would otherwise appear at the first spawn.
if ! "$PYTHON" -c 'import unisolate' 2>/dev/null; then
    die "unisolate is not importable.
       Install it first:  sudo ./install.sh   (in the unisolate repository)"
fi
UNISOLATE_VER=$("$PYTHON" -c 'import unisolate; print(unisolate.__version__)')

# --- 2. destination --------------------------------------------------------

SITE=${HEURENA_PREFIX:-$("$PYTHON" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')}
DEST="$SITE/heurena_sandbox"

say "  python     $(command -v "$PYTHON") ($("$PYTHON" -V 2>&1))"
say "  unisolate  $UNISOLATE_VER"
say "  source     $REPO"
say "  install to $DEST"
say ""

# --- 3. copy the package ---------------------------------------------------

# Recreate rather than merge, for the same reason unisolate does: a stale .pyc
# from a module that no longer exists is confusing rather than harmless.
rm -rf "$DEST"
mkdir -p "$DEST"

# Every .py, no exceptions. rpc_client.py is not merely imported -- evaluation
# copies it into each evaluation directory so the judge can `import rpc_client`
# from a bare temp directory. A build that dropped it would install cleanly and
# then fail at the first spawn.
find "$REPO/src/heurena_sandbox" -name '*.py' -type f | while read -r f; do
    rel=${f#"$REPO/src/heurena_sandbox/"}
    mkdir -p "$DEST/$(dirname "$rel")"
    cp "$f" "$DEST/$rel"
done

# root-owned, not writable by group or other. Less critical than for unisolate
# -- there is no root-owned shim here that a pool uid could rewrite -- but the
# package does decide how players are caged, so a pool uid that could edit it
# would only have to wait for the next evaluation.
chown -R root:root "$DEST"
chmod -R u=rwX,go=rX "$DEST"

say "  package    $(find "$DEST" -name '*.py' | wc -l) files, root-owned, go-w"

# --- 4. copy the command ---------------------------------------------------

install -o root -g root -m 0755 "$REPO/bin/heurena-sandbox" /usr/local/bin/heurena-sandbox
say "  command    /usr/local/bin/heurena-sandbox"

# --- 5. prove it works -----------------------------------------------------

# Checked from a directory that is not the repo: the whole point is that the
# command works anywhere, and running it from $REPO would pass even if the
# package were not installed at all.
if ( cd / && heurena-sandbox --version ) >/dev/null 2>&1; then
    VER=$(cd / && heurena-sandbox --version)
    say ""
    say "installed $VER"
    say ""
    say "next:  sudo heurena-sandbox --show-token"
    say "       (paste that into the server's sandbox whitelist)"
    say "note:  the token, the lock, the temp root and the cgroup tree are"
    say "       created on first use"
else
    die "installed, but 'heurena-sandbox --version' fails -- check PYTHONPATH / site directory"
fi
