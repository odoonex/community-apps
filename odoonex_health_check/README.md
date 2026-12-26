# Server Health Check

A small app for people who run their own Odoo. It adds one screen, **Settings > Health Check**, that answers three questions:

- **Do the scheduled jobs run?** It lists jobs that are late and jobs that fail, and says when the scheduler seems to have stopped.
- **Does mail go out?** It counts emails that are stuck in the queue and emails that failed in the last 7 days, with the kind of failure.
- **When did the last backup work?** It shows what your backup script reported: when, how big, and whether the attachments were in it.

Each part is rated Good, Not known, Needs attention or Problem. The worst part sets the overall result.

Only administrators (the "Settings" access right) can open the screen.

## Install

1. Use the branch of this repository that matches your Odoo version.
2. Put the `odoonex_health_check` folder in one of the folders listed in `addons_path` in your Odoo configuration file.
3. Restart Odoo. With developer mode on, open **Apps** and choose **Update Apps List**.
4. Search for "Server Health Check" and install it. It only needs Odoo's own Discuss app (`mail`).

## Set up the backup part

Odoo can't know about backups that are made outside of it. Until your backup script reports in, the screen says "Not known". It never guesses.

The script reports by adding one line to a table in the Odoo database. It uses the database access it already has, so there is no web address to protect and no key to store.

### Use the example script

`examples/backup_with_report.sh` makes a full backup and reports it:

```bash
./backup_with_report.sh mycompany /var/lib/odoo/filestore/mycompany /backups
```

The three values are the database, its attachments folder (`filestore/<database>` inside Odoo's data folder) and the folder for the backups. It needs `pg_dump`, `pg_restore`, `psql` and `tar`, and it reads the usual PostgreSQL settings such as `PGHOST`, `PGUSER` and `~/.pgpass`.

Before it reports success, it reads both files back and checks that the attachments the database lists are in the copy. If more than one in ten is missing, the backup counts as failed.

Run it once a day with cron or a systemd timer. Copying the files to another machine and deleting old ones is up to you.

### Or add a report to your own script

Take the time before the backup starts, and report only after you have checked the files:

```bash
taken_at=$(date -u '+%Y-%m-%d %H:%M:%S')

# ... your backup and your checks ...

psql --dbname=mycompany --set=ON_ERROR_STOP=1 \
    --set=taken_at="$taken_at" --set=status=ok \
    --set=database_bytes=123456789 --set=files_bytes=987654321 <<'SQL'
INSERT INTO odoonex_backup_report
    (database_name, taken_at, status, database_bytes, files_bytes)
VALUES
    (current_database(), :'taken_at', :'status', :'database_bytes', :'files_bytes');
SQL
```

| Column | Meaning |
| --- | --- |
| `database_name` | The database that was backed up. Reports for another name are ignored. |
| `taken_at` | When the backup started, in UTC. |
| `status` | `ok` or `failed`. |
| `database_bytes` | Size of the database file. An `ok` without a size doesn't count. |
| `files_bytes` | Size of the attachments file. Use 0 if the backup has no attachments. |

If the script uses its own database user, that user needs these rights:

```sql
GRANT INSERT ON odoonex_backup_report TO my_backup_user;
GRANT USAGE ON SEQUENCE odoonex_backup_report_id_seq TO my_backup_user;
```

## Settings

With developer mode on, open **Settings > Technical > System Parameters**. A value that isn't a whole number above zero is ignored, and the default applies.

| Key | Default | Meaning |
| --- | --- | --- |
| `odoonex_health_check.job_late_minutes` | 60 | A job is late when it is overdue by this many minutes. |
| `odoonex_health_check.mail_stuck_minutes` | 120 | An email is stuck when it has waited this many minutes. |
| `odoonex_health_check.backup_max_age_hours` | 26 | The oldest that the last good backup may be. For weekly backups, use 170. |

## What it can't do

- **It doesn't warn you.** It shows the state when you open it. It sends no email or message.
- **It can't see a server that is down.** If Odoo doesn't answer, neither does this screen. Watch that from another machine.
- **It hasn't opened your backups.** It repeats what your script reported. Only a test restore proves that a backup works.
- **It can't tell whether an email arrived,** only whether Odoo handed it over. Odoo also deletes many sent emails, so the screen doesn't count those.
- **It can't say why a job failed.** Odoo writes that to the server log.
- **A job that Odoo switched off leaves little trace.** After a week of failures Odoo turns a job off and clears its failure count. The screen counts jobs that ran before and are now off, but can't tell who switched them off.
- **It needs a server you control.** Odoo Online doesn't accept custom apps, and on Odoo.sh the hosting takes care of backups.

## Privacy and security

- It connects to nothing and sends nothing anywhere.
- It shows counts and dates for mail. It never shows subjects, addresses, contents, passwords or Odoo's own error text.
- Everything is read with the administrator's own rights.
- Backup reports are read-only in Odoo, even for administrators, so nobody can mark a backup as good by hand. Anyone who can write to your database directly can, and they could change anything else in Odoo too.
- Reports older than 90 days are deleted, except the last good one.

Uninstalling the app deletes the reports and their table. Remove the report from your backup script as well.

## Run the tests

```bash
odoo-bin -d a_new_test_database -i odoonex_health_check --test-tags /odoonex_health_check --stop-after-init
```

## Licence

LGPL-3. Made by [OdooNex](https://odoonex.com).
