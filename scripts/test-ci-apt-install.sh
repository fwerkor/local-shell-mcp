#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=/dev/null
source "$(dirname "$0")/ci-apt-install.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
printf 'index\n' > "$tmp/Packages"

# Mock only the OS and commands: exercise the real recovery and source writer.
hosted_ubuntu() {
    # shellcheck disable=SC2034
    arch=$test_arch
    # shellcheck disable=SC2034
    codename=noble
    [[ $test_hosted == true ]]
}
sleep() { :; }
sudo() {
    case "$1" in
        tee)
            cat > "$tmp/$(basename "$2")"
            if [[ $2 == /etc/apt/ci-ubuntu.list ]]; then
                cat "$tmp/ci-ubuntu.list" >> "$tmp/sources"
            fi
            ;;
        apt-get)
            local arg
            for arg in "$@"; do
                case "$arg" in
                    update)
                        echo update >> "$tmp/calls"
                        return 0 ;;
                    indextargets)
                        echo indexes >> "$tmp/calls"
                        if [[ $scenario == empty ]] ||
                           { [[ $scenario == recover ]] && [[ $(grep -c '^update$' "$tmp/calls") == 1 ]]; }; then
                            return 0
                        fi
                        printf 'Packages %s\n' "$tmp/Packages"
                        return 0 ;;
                    --download-only)
                        echo download >> "$tmp/calls"
                        if [[ $scenario == download-fail && $(grep -c '^download$' "$tmp/calls") == 1 ]]; then
                            return 1
                        fi
                        return 0 ;;
                    --no-download)
                        echo install >> "$tmp/calls"
                        [[ $scenario != dpkg-fail ]]
                        return ;;
                esac
            done
            return 99 ;;
        *) return 99 ;;
    esac
}

reset() {
    scenario=$1
    test_arch=${2:-amd64}
    test_hosted=${3:-true}
    : > "$tmp/calls"
    : > "$tmp/sources"
}
expect_calls() {
    diff -u <(printf '%s\n' "$@") "$tmp/calls"
}

reset recover
install_ci_packages clang
expect_calls update indexes update indexes download install
grep -q 'https://archive.ubuntu.com/ubuntu noble main' "$tmp/sources"
grep -q 'https://azure.archive.ubuntu.com/ubuntu noble main' "$tmp/sources"
grep -q 'Dir::Etc::sourceparts "-";' "$tmp/99-ci-ubuntu-sources"
grep -q 'signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg' "$tmp/sources"

reset empty
if install_ci_packages clang; then
    echo 'accepted empty APT indexes' >&2
    exit 1
fi
expect_calls update indexes update indexes update indexes update indexes

reset download-fail arm64
install_ci_packages clang
expect_calls update indexes download update indexes download install
grep -q 'https://ports.ubuntu.com/ubuntu-ports noble-security main' "$tmp/sources"
if grep -q 'azure.archive' "$tmp/sources"; then exit 1; fi

reset dpkg-fail
if install_ci_packages clang; then exit 1; fi
expect_calls update indexes download install

reset normal amd64 false
install_ci_packages clang
expect_calls update indexes download install
test ! -s "$tmp/sources"

reset normal
main --prepare
expect_calls update indexes

reset normal
CI_APT_INITIAL_MIRROR=azure main --prepare
expect_calls update indexes
grep -q 'https://azure.archive.ubuntu.com/ubuntu noble main' "$tmp/sources"

reset normal
main --optional qemu-utils
expect_calls download install

echo 'APT recovery tests passed'
