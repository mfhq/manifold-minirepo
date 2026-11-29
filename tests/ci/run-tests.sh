#!/bin/bash
#
# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0
#
# Run the tests of mrepo in the CI container (see Containerfile).
#
set -euo pipefail

cd "$(dirname "$0")/../.."

# the repository tests are skipped if libmanifold can not be loaded, so we check it first
python3 -c 'import manifold_mrepo.bindings'

junit_xml=$(mktemp --suffix=.xml)
python3 -m pytest -v -rs -p no:cacheprovider --junitxml="$junit_xml"

# fail if tests were skipped, as that means lost coverage (e.g. if openssl is missing)
python3 - "$junit_xml" << 'EOF'
import sys
import xml.etree.ElementTree as ET

skipped = [
    '{}.{}'.format(case.get('classname'), case.get('name'))
    for case in ET.parse(sys.argv[1]).iter('testcase')
    if case.find('skipped') is not None
]
if skipped:
    sys.exit('Tests were skipped: ' + ', '.join(skipped))
EOF
