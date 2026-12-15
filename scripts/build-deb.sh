#!/usr/bin/env bash
# Build the ghosts .deb in a Debian container, then install-and-run test it.
#
#   scripts/build-deb.sh            build + test  → dist/ghosts.deb
#   scripts/build-deb.sh --no-test  build only
#
# Needs only Docker and git, so it works from macOS.  Builds from the
# committed tree (git archive HEAD); uncommitted changes are not included.
# dist/ghosts.deb is the release asset name the README's download link expects.

set -euo pipefail

BUILD_IMAGE="debian:bookworm"
TEST_IMAGES=("ubuntu:24.04" "debian:bookworm")

run_tests=1
for arg in "$@"; do
    case "$arg" in
        --no-test) run_tests=0 ;;
        -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

cd "$(git rev-parse --show-toplevel)"
command -v docker >/dev/null || { echo "error: docker not found" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "error: docker daemon not running" >&2; exit 1; }

# ── Version check: pyproject.toml and debian/changelog must agree ─────────────
py_ver=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
deb_full=$(head -1 debian/changelog | sed -n 's/^ghosts (\(.*\)).*/\1/p')
deb_ver=${deb_full%-*}
deb_dist=$(head -1 debian/changelog | sed -n 's/^ghosts ([^)]*) \([^;]*\);.*/\1/p')
if [[ "$py_ver" != "$deb_ver" ]]; then
    echo "error: version mismatch: pyproject.toml=$py_ver debian/changelog=$deb_full" >&2
    echo "       bump both (dch -v $py_ver-1 \"...\" or edit debian/changelog)" >&2
    exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
    echo "warning: uncommitted changes are NOT included (building HEAD $(git rev-parse --short HEAD))" >&2
fi

# ── Build ─────────────────────────────────────────────────────────────────────
mkdir -p dist
rm -f dist/ghosts.deb dist/build.log
echo "==> building ghosts $deb_full from $(git rev-parse --short HEAD) in $BUILD_IMAGE"

# Source goes in via stdin and the .deb comes out via stdout (as tar streams)
# rather than a bind mount: Docker Desktop doesn't share every host path.
git archive HEAD | docker run --rm -i "$BUILD_IMAGE" bash -c '
    set -e
    mkdir -p /build/src && tar -x -C /build/src && cd /build/src
    {
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
            build-essential debhelper dh-python python3-all
        dpkg-buildpackage -us -uc -b
    } >/build/build.log 2>&1 || { tail -30 /build/build.log >&2; exit 1; }
    cd /build && mv ghosts_*_all.deb ghosts.deb && tar -c ghosts.deb build.log
' | tar -x -C dist

[[ -f dist/ghosts.deb ]] || { echo "error: build produced no .deb (see above)" >&2; exit 1; }
echo "==> built dist/ghosts.deb ($(wc -c < dist/ghosts.deb | tr -d ' ') bytes)"

# ── Test: clean install + run every scene in a pty ────────────────────────────
SMOKE_PY='
import os, pty, time, select, struct, fcntl, termios, sys
sys.path.insert(0, "/usr/lib/ghosts")
from main import SCENE_CLASSES
pid, fd = pty.fork()
if pid == 0:
    os.environ["TERM"] = "xterm-256color"
    os.execvp("ghosts", ["ghosts"])
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
out = 0
def drain(secs):
    global out
    end = time.time() + secs
    while time.time() < end:
        if select.select([fd], [], [], 0.05)[0]:
            try: out += len(os.read(fd, 65536))
            except OSError: return
for _ in SCENE_CLASSES:          # visit every scene once
    drain(0.5); os.write(fd, b"\t")
os.write(fd, b"q"); drain(1.0)
_, status = os.waitpid(pid, 0)
code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128
print(f"    ran {len(SCENE_CLASSES)} scenes, exit {code}, {out} bytes drawn")
sys.exit(0 if code == 0 and out > 10000 else 1)
'

if (( run_tests )); then
    for img in "${TEST_IMAGES[@]}"; do
        echo "==> testing on $img"
        tar --no-xattrs -c -C dist ghosts.deb | docker run --rm -i -e SMOKE_PY="$SMOKE_PY" "$img" bash -c '
            set -e
            mkdir /t && tar -x -C /t
            apt-get update -qq >/dev/null
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq /t/ghosts.deb >/t/apt.log 2>&1 \
                || { echo "    install FAILED:" >&2; tail -15 /t/apt.log >&2; exit 1; }
            echo "    installed: $(readlink /usr/bin/ghosts)"
            python3 -c "$SMOKE_PY"
        '
    done
fi

echo
echo "==> dist/ghosts.deb  ghosts $deb_full"
echo "    sha256 $(shasum -a 256 dist/ghosts.deb | cut -d" " -f1)"
echo
if [[ "$deb_dist" == "UNRELEASED" ]]; then
    echo "NOTE: debian/changelog is still UNRELEASED: this is a draft build, not for publishing."
    echo "To release: change UNRELEASED to unstable, set the entry's date to now"
    echo "(date -R), commit and push, re-run this script, then:"
else
    echo "To publish (after committing and pushing the version bump):"
fi
echo "    gh release create v$py_ver dist/ghosts.deb --target \$(git rev-parse HEAD) --title \"Ghosts v$py_ver\" --generate-notes"
