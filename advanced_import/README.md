# Advanced Import

Odoo's own import, with an undo button and clear errors. It works on the same import
screen, for every kind of record.

![Two invoices with a problem, and the button to import the rest](static/description/problems.png)

- **Undo.** One press deletes what a file added and puts back the old values it changed.
- **Every problem at once.** Each one shows the row, the column and the value in your
  file, and often the right name: "Did you mean Azure Interior?"
- **Go on without the bad rows.** Import the rest, and get the bad rows as an Excel file
  that says what is wrong with each. Fix it and import it again.
- **Whole records only.** If one line of an invoice is wrong, the whole invoice stays out,
  and the Excel file holds the invoice with all its lines.
- **Stopped halfway?** It says how many records are saved. Then you keep them and go
  on, or undo them.
- **No doubles.** For rows that are already in Odoo, choose a column such as the email,
  and update those records or skip them.

![What undoing an import does](static/description/undo.png)

## Install

1. Take the branch of your Odoo version: `18.0`, `19.0` or `20.0`.
2. Copy the folder `advanced_import` into a folder of your Odoo's `addons_path`, and
   restart Odoo.
3. Sign in as an administrator, turn on the developer mode, and choose
   **Apps > Update Apps List**.
4. In **Apps**, search for "Advanced Import" and install it.

It needs only Odoo's own import, which every Odoo has, and no extra Python packages.

## Use

1. Import a file as always: open a list, press the gear, then **Import records**
   (**Import** on Odoo 20).
2. Press **Import**. All rows are checked before anything is saved.
3. If some have a problem, press **Import the rest without them**, or fix your file and
   load it again.
4. To undo, press **Undo** in the message at the end. Later, press the gear, then
   **Past imports**.

## What undo leaves alone

It first shows what it will do. It keeps a record, and says why, when:

- other records use it, like a contact with an order made after the import,
- somebody changed it after the import, unless you choose to delete those too,
- Odoo doesn't allow deleting it, like a posted invoice.

A record and its lines stay together or go together.

## Who can undo

The person who imported the file, and administrators. Undo uses that person's own access
rights. Everyone else sees only their own imports.

## Good to know

- You can undo an import for 90 days. To change that, set the system parameter
  `advanced_import.keep_days`.
- An empty cell clears the value of a record that you update, as in Odoo's own import.
  The check tells you how many values that is.
- Imports from before you installed this app can't be undone.
- Undo doesn't take back emails that were sent, or what other apps did with the records.
- Very large files still need the page to stay open until they are done.

## Versions

Tested on Odoo Community 18.0, 19.0 and 20.0, one branch for each.

It has no outside services: no tracking and no calls home.

Licence: LGPL-3.
