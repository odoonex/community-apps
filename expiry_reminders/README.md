# Expiry Reminders

Licenses, insurance, certificates, contracts: add each one with its last day, and
Odoo reminds the responsible person before it runs out.

![The list of documents, the first to expire on top](static/description/list.png)

- **Three reminders.** For an insurance, 30 days before, 7 days before, and on the
  last day. Each kind of document has its own days, and you can change them for one
  document.
- **By email or in the Odoo inbox,** whichever the person chose in their Odoo
  preferences. The document also goes on their list of activities.
- **One button to renew.** Enter the new date and add the new file. The reminders
  start again, and the earlier file stays in the history.
- **Nothing gets lost when someone leaves.** If the responsible person is archived,
  the reminders go to the administrators of this app.
- **On the contact too.** A supplier's page shows how many of these documents it has.

![One document](static/description/document.png)

## Install

1. Take the branch of your Odoo version: `18.0`, `19.0` or `20.0`.
2. Copy the folder `expiry_reminders` into a folder of your Odoo's `addons_path`, and
   restart Odoo.
3. Sign in as an administrator, turn on the developer mode, and choose
   **Apps > Update Apps List**.
4. In **Apps**, search for "Expiry Reminders" and install it.

It needs Odoo's own Discuss app and no extra Python packages. For reminders by email,
it also needs an outgoing mail server.

## Use

1. Open **Expiry Reminders** and press **New**.
2. Enter the name, the kind, the last day on which it is valid, and who is responsible.
3. When you get a reminder and have the new document, press **Renew**.

Do you already keep a list in a spreadsheet? Odoo's own import works here.
It needs columns for the document, the kind and the last day.

## Who sees what

- Everyone sees the documents that they added or are responsible for.
- Followers of a document can read it and write messages about it. So to share one with
  a colleague, add them as a follower.
- Administrators of this app see all documents of their companies and set up the kinds.
  Choose them in **Settings > Users**, under **Expiry Reminders**.

## Good to know

- A document is valid up to and including its last day.
- Reminders go out after 7 in the morning, in the time zone of the responsible person.
- Marking the activity as done without a new date doesn't stop the next reminder.
  Archive a document that you no longer need.
- If you add a document late, you get only the reminder that is due now.
- New days on a kind count for new documents. The ones that you already have keep theirs.
- Odoo's Fleet app has its own reminders for vehicle contracts, and its Employees app has
  its own dates for contracts and work permits. This app doesn't read those.
- It doesn't send anything to suppliers.

## Versions

Tested on Odoo Community 18.0, 19.0 and 20.0, one branch for each.

It has no outside services: no tracking and no calls home.

Licence: LGPL-3.
