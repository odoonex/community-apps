# Free Odoo apps by Odoonex

Free apps for people who run Odoo Community. Every app here depends only on Odoo Community, connects to no outside service, and is licensed under the LGPL-3.

| App | What it does |
| --- | --- |
| [Server Health Check](odoonex_health_check) | Finds the hidden problems of an Odoo server with 51 checks, says what to do about each one, repairs some, and keeps watch every day. |
| [Access Explainer](access_explainer) | Says why someone can't see, edit, create or delete a record, and which group would change it. |
| [Lists by Email](lists_by_email) | Emails a saved list as an Excel file on a schedule, to each person with their own access rights. |
| [Expiry Reminders](expiry_reminders) | Reminds the right person before a license, an insurance or a supplier's certificate runs out. |
| [Advanced Import](advanced_import) | Checks a whole file before it is saved, shows every problem with its row, exports the bad rows to fix, and undoes an import with one press. |

## Versions

Each Odoo version has its own branch: `20.0`, `19.0` and `18.0`. On each of them, every app was installed on that version of Odoo Community and passed its tests.

## Install

```bash
git clone --branch 20.0 https://github.com/odoonex/community-apps.git odoonex-community-apps
```

Use the branch for your Odoo version, add the new folder to `addons_path` in your Odoo configuration file, restart Odoo, and update the apps list. Each app's own readme has the details.

## Problems and ideas

Please open an issue. Say which Odoo version you use, and leave out passwords, customer data and anything else that is private.

These apps come without any warranty. Try them on a copy of your database first.

## Licence

[LGPL-3](LICENSE), which builds on the [GPL-3](COPYING).
