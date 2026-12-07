#!/usr/bin/env bash
set -euo pipefail

apt_get() {
    sudo apt-get \
        -o Acquire::ForceIPv4=true \
        -o Acquire::Retries=2 \
        -o Acquire::http::Timeout=20 \
        -o Acquire::https::Timeout=20 \
        -o DPkg::Lock::Timeout=120 "$@"
}

# Use a separate APT configuration on disposable hosted runners. In particular,
# an empty sources.list.d is a successful no-op for apt-get update. Do not rely
# on the runner's mirror list, cloud provider, or optional third-party feeds.
# Keep the original files intact; subsequent tools (e.g. Playwright) also see
# the repaired configuration. Never override a developer/self-hosted system.
hosted_ubuntu() {
    [[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || return 1
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ ${ID:-} == ubuntu ]] || return 1
    codename=${VERSION_CODENAME:?Ubuntu codename missing}
    arch=$(dpkg --print-architecture)
}

write_ubuntu_sources() {
    local arch=$1 codename=$2 mirror=$3 archive security
    [[ $codename =~ ^[a-z][a-z0-9-]*$ ]] || return 1
    case "$arch" in
        amd64)
            archive=https://archive.ubuntu.com/ubuntu
            security=https://security.ubuntu.com/ubuntu
            if [[ $mirror == azure ]]; then
                archive=https://azure.archive.ubuntu.com/ubuntu
                security=$archive
            fi
            ;;
        arm64|armhf|ppc64el|riscv64|s390x)
            archive=https://ports.ubuntu.com/ubuntu-ports
            security=$archive
            ;;
        *) echo "Unsupported Ubuntu CI architecture: $arch" >&2; return 1 ;;
    esac

    {
        for suite in "$codename" "$codename-updates" "$codename-backports"; do
            printf 'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] %s %s main restricted universe multiverse\n' "$archive" "$suite"
        done
        printf 'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] %s %s-security main restricted universe multiverse\n' "$security" "$codename"
    } | sudo tee /etc/apt/ci-ubuntu.list >/dev/null || return 1
    printf '%s\n' \
        'Dir::Etc::sourcelist "/etc/apt/ci-ubuntu.list";' \
        'Dir::Etc::sourceparts "-";' \
        'APT::Update::Error-Mode "any";' \
        'Acquire::Retries "2";' \
        'Acquire::http::Timeout "20";' \
        'Acquire::https::Timeout "20";' \
        | sudo tee /etc/apt/apt.conf.d/99-ci-ubuntu-sources >/dev/null || return 1
    echo "APT: Ubuntu $codename/$arch using $archive"
}

# A successful update is insufficient: APT can exit zero with zero sources.
# Check that it sees at least one actual binary package index on disk.
verify_package_indexes() {
    local targets kind path
    # shellcheck disable=SC2016
    targets=$(apt_get indextargets --format '$(IDENTIFIER) $(FILENAME)') || return 1
    while read -r kind path; do
        if [[ $kind == Packages && -s $path ]]; then
            return 0
        fi
    done <<< "$targets"
    echo 'APT: update produced no usable package indexes' >&2
    return 1
}

install_ci_packages() {
    local arch='' codename='' hosted=false attempt mirror offset=0
    local -a packages=("$@")
    if hosted_ubuntu; then
        hosted=true
    fi
    # Retry the complete refresh/download transaction, not a stale index.
    # Download first so a mirror outage never interrupts dpkg configuration.
    # An outer installer can rotate the first mirror on its own retries.
    [[ ${CI_APT_INITIAL_MIRROR:-official} != azure ]] || offset=1
    for attempt in 1 2 3 4; do
        mirror=official
        if [[ $arch == amd64 && $(((attempt + offset) % 2)) == 0 ]]; then
            mirror=azure
        fi
        if { [[ $hosted == false ]] || write_ubuntu_sources "$arch" "$codename" "$mirror"; } &&
            apt_get -o APT::Update::Error-Mode=any update &&
            verify_package_indexes &&
            { (( ${#packages[@]} == 0 )) ||
                apt_get install -y --download-only --no-install-recommends "${packages[@]}"; }; then
            if (( ${#packages[@]} )); then
                # Do not retry a potentially interrupted dpkg transaction as
                # if it were a mirror failure.
                apt_get install -y --no-download --no-install-recommends "${packages[@]}"
                return $?
            fi
            return 0
        fi
        echo "APT: refresh/download failed (attempt $attempt/4)" >&2
        if (( attempt < 4 )); then
            sleep "$((attempt * 5))"
        fi
    done
    return 1
}

main() {
    case "${1:-}" in
        --prepare)
            [[ $# == 1 ]] || return 2
            install_ci_packages
            ;;
        --optional)
            shift
            (( $# )) || return 2
            # A required package install has already prepared the indexes.
            # Optional packages may legitimately be absent on this architecture.
            apt_get install -y --download-only --no-install-recommends "$@" &&
                apt_get install -y --no-download --no-install-recommends "$@"
            ;;
        '')
            echo "usage: $0 [--prepare | --optional package... | package...]" >&2
            return 2
            ;;
        *) install_ci_packages "$@" ;;
    esac
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    main "$@"
fi
