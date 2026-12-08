#!/bin/sh
#
# Update the catalog of strings that only Gramps Web API has.
#
# Extracts the template (gramps-webapi.pot) from the modules that use
# gramps_webapi.i18n.get_translation, merges it into every existing
# translation and compiles the translations to .mo files. Needs GNU gettext.
#
# Usage: scripts/update_translations.sh [--check]
#   --check  exit with an error if the template is out of date, change nothing

set -eu

cd "$(dirname "$0")/.."

DOMAIN=gramps-webapi
LOCALE_DIR=gramps_webapi/locale
POT="$LOCALE_DIR/$DOMAIN.pot"

extract() {
    # Only these modules: the others use Gramps' own catalog for their _().
    grep -rl --include='*.py' 'get_translation(' gramps_webapi \
        | grep -v '^gramps_webapi/i18n.py$' \
        | sort \
        | xgettext \
            --files-from=- \
            --language=Python \
            --from-code=UTF-8 \
            --keyword=_ \
            --keyword=ngettext:1,2 \
            --add-comments=Translators: \
            --add-location=file \
            --sort-by-file \
            --package-name="Gramps Web API" \
            --msgid-bugs-address="https://github.com/gramps-project/gramps-web-api/issues" \
            --output="$1"
}

# compares two templates, ignoring the creation date that changes every run
same_template() {
    diff -q -I '^"POT-Creation-Date:' "$1" "$2" >/dev/null
}

if [ "${1:-}" = "--check" ]; then
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    extract "$tmp"
    if [ ! -f "$POT" ] || ! same_template "$tmp" "$POT"; then
        echo "$POT is out of date, run scripts/update_translations.sh" >&2
        exit 1
    fi
    exit 0
fi

mkdir -p "$LOCALE_DIR"
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
extract "$tmp"
# keep the old file when only the date changed, to avoid noise in the diff
if [ ! -f "$POT" ] || ! same_template "$tmp" "$POT"; then
    cp "$tmp" "$POT"
fi

for po in "$LOCALE_DIR"/*/LC_MESSAGES/"$DOMAIN".po; do
    [ -f "$po" ] || continue
    msgmerge --quiet --update --backup=none --add-location=file "$po" "$POT"
    msgfmt --check --output-file="${po%.po}.mo" "$po"
done
