# Server Health Check

An audit tool for people who run their own Odoo. It looks for problems that Odoo doesn't show you, says why each one matters and what to do about it, repairs some of them when you say so, and keeps watch every day.

![The overview: a score, the trend and a sorted list of problems](static/description/overview.png)

Open it under **Settings > Health Check**. Only administrators (the "Settings" access right) can see it.

![One finding: why it matters, the details and what to do](static/description/finding.png)

## What it checks

51 checks. Each one names the exact table, record, file or setting.

| Area | Checks |
| --- | --- |
| **Database** | Slow queries (with PostgreSQL's `pg_stat_statements`), fast-growing tables, technical tables that never shrink, dead rows and switched-off cleanup, empty space inside tables, large tables read without an index, broken, double and unused indexes, stuck and blocking transactions, connections running out, record and transaction numbers running out, abandoned replication slots, factory memory settings, PostgreSQL versions without security fixes |
| **Files** | Disk space, attachments whose file is gone, files that no attachment uses, attachments of deleted records, attachments inside the database |
| **Apps and views** | Apps stuck between two states, installed apps without code, new code that was never applied, custom views that don't work, views of removed apps, app views changed by hand |
| **Jobs, mail and backups** | Late, failing and switched-off jobs, stuck and failed emails, missing mail server, mailboxes that are no longer read, missing, old or failed backups |
| **Security** | Passwords everybody knows, an open database manager, development settings, web address without encryption, too many administrators, administrators without a second login step, old API keys, accounts that nobody uses, open sign-up, access rights for visitors without a login, documents that anybody can open, a database user with too many rights, mail passwords sent in readable form |
| **Server setup** | Proxy settings, number of workers, memory and time limits, scheduler, PDF printing |

**What Was Checked** lists every check of a scan with its result. When something can't be checked on your server, it says so and why. It is never counted as good.

## What you do with it

- **To Do** sorts the findings by how bad they are. Open one to see the reason, the details, the advice, and often a command to copy.
- **Repair** shows what will happen and waits for your OK. Then it checks again. The history of each finding shows who repaired it.
- **Ignore** asks for a reason, so that the next administrator knows why. You can set a day to look at it again. An ignored finding comes back when it gets worse.
- **Sizes and Growth** shows how large each table and each kind of attachment is, and how much it grew in a week.
- **Download Report** makes a PDF of the whole result. Lists can be exported to Excel as usual.

### Repairs

| Repair | What it does |
| --- | --- |
| Clean up tables | Runs `VACUUM ANALYZE` on tables full of dead rows |
| Send emails again, or now | Puts failed emails back in the queue, or starts the mail job. Wrong addresses are left out. **The emails are really sent.** |
| Turn on a job | Switches a scheduled job on that Odoo switched off |
| Cancel waiting changes | Puts apps back that wait for an install, update or removal |
| Turn off a view | Archives a custom view that doesn't work, or views of a removed app |
| Build page files again | Removes broken entries of Odoo's own styles and scripts. Odoo makes them again. |
| Close sign-up | Sets customer accounts back to "On invitation", on every website. Not offered when you have an online shop |

No repair deletes a document or a business record. For everything else you get advice and a command, and you decide.

### The score

It starts at 100. Each open finding takes a share of what is left: 25% for a critical one, 10% for a high one, 4% for a medium one and 1% for a low one. From each check, only the two worst findings count. With an open critical finding the score is never above 49, and with an open high one never above 79. Ignored findings don't count.

### Every day

A scheduled job scans every night and keeps the results for a year. When there is a new problem, or one that got worse, the administrators you choose get an activity in Odoo, and an email if Odoo can send one. Under **Settings** you choose who that is, from which severity on, and the limits for late jobs, stuck mail and old backups.

## Install

1. Use the branch of this repository that matches your Odoo version.
2. Put the `odoonex_health_check` folder in one of the folders listed in `addons_path` in your Odoo configuration file.
3. Restart Odoo. With developer mode on, open **Apps** and choose **Update Apps List**.
4. Search for "Server Health Check" and install it. It only needs Odoo's own Discuss app (`mail`).

From version 1, replace the folder, restart Odoo and update the app. Your backup reports and settings stay, and your backup script keeps working.

### Slow queries

PostgreSQL only records them when `pg_stat_statements` is on. If it is off, the app shows how to turn it on.

## Set up the backup part

Odoo can't know about backups that are made outside of it. Until your backup script reports in, the app says that nobody knows. It never guesses.

The script reports by adding one line to a table in the Odoo database. It uses the database access it already has, so there is no web address to protect and no key to store.

### Use the example script

`examples/backup_with_report.sh` makes a full backup and reports it:

```bash
./backup_with_report.sh mycompany /var/lib/odoo/filestore/mycompany /backups
```

The three values are the database, its attachments folder (`filestore/<database>` inside Odoo's data folder) and the folder for the backups. It needs `pg_dump`, `pg_restore`, `psql` and GNU `tar`, and it reads the usual PostgreSQL settings such as `PGHOST`, `PGUSER` and `~/.pgpass`.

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

## How heavy is a scan?

It only reads. Each database query is stopped after 5 seconds, each check that looks at files or views after about 15, and the whole scan after about a minute. What didn't fit is listed as not checked. On a very large server, let the nightly scan do the work.

## What it can't do

- **It can't see a server that is down.** If Odoo doesn't answer, neither does this app, and if the scheduler stops, so does the daily scan. Watch both from another machine.
- **It hasn't opened your backups.** It repeats what your script reported. Only a test restore proves that a backup works.
- **It can't tell whether an email arrived,** only whether Odoo handed it over.
- **It can't say why a job failed.** Odoo writes that to the server log.
- **It sees one moment.** A stuck transaction only shows while it is stuck.
- **Some numbers are estimates.** PostgreSQL's own statistics say how many rows a table has and how much of it is empty.
- **It is not a penetration test.** It checks known settings and rights. It doesn't attack anything, and it doesn't read the code of your apps.
- **It needs a server you control.** Odoo Online doesn't accept custom apps.

## Privacy and security

- It connects to nothing and sends nothing anywhere, apart from the alerts you choose.
- It never shows passwords, keys, or the subject, address or content of an email. Queries are shown without their values.
- It does show administrators the names and logins of other users, and the names of files.
- Results are read-only, even for administrators. Repairs and ignored findings are recorded with the name of the person.
- Nobody can mark a backup as good by hand inside Odoo. Anyone who can write to your database directly can, and they could change anything else in Odoo too.

Uninstalling the app deletes its results, the backup reports and their table. Remove the report from your backup script as well.

## For developers

To add a check, inherit `odoonex.health.audit`, add a line to `_get_checks`, and write `_check_<code>`. It returns a list of `self._finding(...)`, or raises `CheckSkipped` with the reason. A repair is `_fix_<code>`.

Run the tests on a new database:

```bash
odoo-bin -d a_new_test_database -i odoonex_health_check --test-tags /odoonex_health_check --stop-after-init
```

## Licence

LGPL-3. Made by [OdooNex](https://odoonex.com).
