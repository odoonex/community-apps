#!/usr/bin/env bash
# Back up one Odoo database with its attachments, check both files, and report
# the result to the Server Health Check app.
#
# Usage: backup_with_report.sh DATABASE FILESTORE_FOLDER BACKUP_FOLDER
# e.g.   backup_with_report.sh mycompany /var/lib/odoo/filestore/mycompany /backups
#
# pg_dump and psql read the usual PostgreSQL settings (PGHOST, PGPORT, PGUSER and
# a ~/.pgpass file), so no password belongs in this file.
set -euo pipefail
umask 077

if [ "$#" -ne 3 ]; then
    echo "Usage: $0 DATABASE FILESTORE_FOLDER BACKUP_FOLDER" >&2
    exit 2
fi
database=$1
filestore=$2
target=$3

taken_at=$(date -u '+%Y-%m-%d %H:%M:%S')
name="$target/$database-$(date -u '+%Y%m%dT%H%M%SZ')"

# report STATUS DATABASE_BYTES FILES_BYTES
report() {
    psql --no-psqlrc --quiet --dbname="$database" --set=ON_ERROR_STOP=1 \
        --set=taken_at="$taken_at" --set=status="$1" \
        --set=database_bytes="$2" --set=files_bytes="$3" <<'SQL'
INSERT INTO odoonex_backup_report
    (database_name, taken_at, status, database_bytes, files_bytes)
VALUES
    (current_database(), :'taken_at', :'status', :'database_bytes', :'files_bytes');
SQL
}

failed() {
    trap - ERR
    echo "The backup of $database failed." >&2
    report failed 0 0 || echo "The failure could not be reported to Odoo either." >&2
    exit 1
}
trap failed ERR

# Work under a temporary name, so that a half-made backup never looks like a good one.
work=$(mktemp -d "$name.unfinished.XXXXXX")
trap 'rm -rf "$work"' EXIT

# The database first, then the attachments. Odoo adds a file before it saves the
# record that points to it, so this order can't miss a file the database knows.
pg_dump --format=custom --file="$work/database.dump" "$database"
psql --no-psqlrc --quiet --tuples-only --no-align --dbname="$database" --set=ON_ERROR_STOP=1 \
    --command="SELECT DISTINCT store_fname FROM ir_attachment WHERE store_fname IS NOT NULL" \
    | LC_ALL=C sort > "$work/expected"
# Odoo adds and removes files while tar reads, and tar then ends with 1. That is
# fine, because the check below looks for every file the database needs. Any
# higher number is a real error, like an unreadable file or a full disk.
tar_status=0
tar --create --gzip --file="$work/filestore.tar.gz" --directory="$filestore" \
    --warning=no-file-changed --warning=no-file-removed . || tar_status=$?
[ "$tar_status" -le 1 ]

# Read both files back. A cut-off or damaged file stops here, before the report.
pg_restore --file=/dev/null "$work/database.dump"
tar --list --gzip --file="$work/filestore.tar.gz" | sed 's|^\./||' | LC_ALL=C sort > "$work/copied"

# A wrong folder also makes a fine archive. Compare it with what the database expects.
# A few lost files are common in older databases, so only stop above one in ten.
expected=$(wc -l < "$work/expected")
missing=$(LC_ALL=C comm -23 "$work/expected" "$work/copied" | wc -l)
if [ "$missing" -gt 0 ]; then
    echo "Attachments in the database that are not in $filestore: $missing of $expected." >&2
fi
[ "$((missing * 10))" -le "$expected" ]

database_bytes=$(wc -c < "$work/database.dump")
files_bytes=$(wc -c < "$work/filestore.tar.gz")
mv "$work/database.dump" "$name.dump"
mv "$work/filestore.tar.gz" "$name.filestore.tar.gz"

# The backup is good from here on, so a failed report must not call it a failure.
trap - ERR
if ! report ok "$database_bytes" "$files_bytes"; then
    echo "The backup worked, but it could not be reported to Odoo." >&2
    exit 1
fi
echo "Backed up $database to $name.*"

# Copying the two files to another machine, and deleting old ones, is up to you.
# A backup that sits on the same disk as Odoo is lost together with it.
