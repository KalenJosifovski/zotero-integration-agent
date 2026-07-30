#!/bin/zsh
set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
plugin_dir="${project_dir}/zotero-plugin"
output_dir="${project_dir}/dist"
output_file="${output_dir}/zotero-integration-bridge.xpi"

mkdir -p -- "$output_dir"
(cd "$plugin_dir" && zip -q -r -FS "$output_file" manifest.json bootstrap.js prefs.js updates.json content)
print -- "$output_file"
