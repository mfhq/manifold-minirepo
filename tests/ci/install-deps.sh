#!/bin/bash
#
# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0
#
set -euo pipefail

MANIFOLD_GIT=${MANIFOLD_GIT:-https://github.com/ximion/manifold.git}
MANIFOLD_REF=${MANIFOLD_REF:-main}

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq --no-install-recommends \
    ca-certificates \
    git \
    python3 \
    python3-gi \
    python3-sqlalchemy \
    python3-click \
    python3-zstandard \
    python3-blake3 \
    python3-pytest \
    gir1.2-glib-2.0 \
    gir1.2-appstream-1.0 \
    gir1.2-appstreamcompose-1.0 \
    openssh-client \
    openssl

srcdir=$(mktemp -d)
git clone --depth 1 --recurse-submodules --shallow-submodules --branch "$MANIFOLD_REF" "$MANIFOLD_GIT" "$srcdir"
git -C "$srcdir" log -1 --format='Building libmanifold %h: %s'

# the CI of Manifold knows best what it needs to build
"$srcdir/tests/ci/install-deps.sh"

meson setup "$srcdir/build" "$srcdir" \
    --prefix=/usr \
    --buildtype=debugoptimized \
    -Ddocs=false
meson compile -C "$srcdir/build"
meson install -C "$srcdir/build"
ldconfig

rm -rf "$srcdir"
apt-get clean
