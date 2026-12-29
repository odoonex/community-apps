# Access Explainer

"It works for me, but not for them." Pick a person, paste the address of the
record, and Access Explainer says whether they can see, edit, create or delete
it, why, and which group would change that.

- **The answer is Odoo's own.** It runs Odoo's real check as that user. Nobody's
  password or session is used, and nothing is changed.
- **The reason:** the access rights and rules that allow or stop it, and which of
  the user's groups brings each one. It also spots another company, an archived
  record or user, a missing menu, and fields that the user doesn't see.
- **What would change it:** the smallest groups that would allow it, each tried on
  paper first with everything that it brings along. A group that would make the
  person an administrator is listed last and says so.
- **Compare two people:** see which group makes the difference.

## Install

1. Take the branch of your Odoo version: `18.0`, `19.0` or `20.0`.
2. Copy the folder `access_explainer` into a folder of your Odoo's `addons_path`,
   and restart Odoo.
3. Sign in as an administrator, turn on the developer mode, and choose
   **Apps > Update Apps List**.
4. In **Apps**, remove the "Apps" filter, search for "Access Explainer" and install
   it.

It needs no other apps and no extra Python packages.

## Use

1. Open **Settings > Users & Companies > Access Explainer**.
2. Pick the person.
3. Paste the record's address from your browser, or pick the kind of record and
   type its number.

## Good to know

- Only administrators (the Settings group) can open it.
- An administrator can learn that a record exists, and which rule or company
  stops a user, even when they can't read the record themselves. Its name is
  shown only if they can.
- Some records have their own check in an app's code, like messages and
  activities. The yes or no is still right there, but the reason may only name
  the app, and a suggested group may not be enough.
- An address of your website or customer portal, like `/my/orders/12`, doesn't
  say which kind of record it is. Pick the kind yourself and type the number.
- It explains access to records. It doesn't explain buttons, or filters that hide
  a record from a list.
- It checks with all of the user's companies switched on, and tells you when that
  matters.

## Versions

Tested on Odoo Community 18.0, 19.0 and 20.0, one branch for each.

It has no outside services: no tracking and no calls home.

Licence: LGPL-3.
