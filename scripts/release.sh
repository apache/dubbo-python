#!/usr/bin/env bash
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.

set -euo pipefail
cd "$(dirname "$0")/.."
version=$(uv version --short)
tag="v$version"
if [[ ${GITHUB_REF_TYPE:-} == tag && $GITHUB_REF_NAME != "$tag" ]]; then
  echo "Expected $tag for pyproject.toml" >&2
  exit 1
fi

out=dist/candidate
sdist="$out/apache_dubbo-$version.tar.gz"
wheel="$out/apache_dubbo-$version-py3-none-any.whl"
source="apache-dubbo-python-$version"
case ${1:-candidate} in
  candidate)
    uv lock --check
    mkdir -p dist
    mkdir "$out" || { echo "Move the previous $out aside before building" >&2; exit 1; }
    git archive --format=zip --prefix="$source/" -o "$out/$source-src.zip" HEAD
    uv build --no-create-gitignore --out-dir "$out"
    test -s "$sdist"
    test -s "$wheel"
    uv run --isolated --no-project --with "$wheel" python scripts/check_install.py
    uv publish --dry-run --trusted-publishing never "$sdist" "$wheel"
    (
      cd "$out"
      for file in *.zip *.tar.gz *.whl; do shasum -a 512 "$file" > "$file.sha512"; done
      LC_ALL=C bash -c 'shasum -a 512 -- * > SHA512SUMS'
    )
    ;;
  publish)
    [[ ${GITHUB_REF:-} == "refs/tags/$tag" && ${GITHUB_REPOSITORY:-} == apache/dubbo-python &&
       ${GITHUB_EVENT_NAME:-} == workflow_dispatch && ${GITHUB_ACTIONS:-} == true ]]
    uv publish --trusted-publishing always "$sdist" "$wheel"
    ;;
  *) echo "Usage: bash scripts/release.sh [candidate|publish]" >&2; exit 2 ;;
esac
