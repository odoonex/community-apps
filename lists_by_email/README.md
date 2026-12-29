# Lists by Email

"Every Monday at 8, send me and Sam the open orders." Pick a filter that you
saved in any list, choose who gets it and when, and Odoo mails it as an Excel
file.

- **Everyone gets their own file,** made with their own access rights. Nobody
  receives a record that they can't open in Odoo.
- **"My" filters work for everyone.** With "My tasks", each person gets their own
  tasks. Dates like "the last 30 days" are worked out again every time.
- **The same as on the screen.** A filter saved in the customer invoices gives
  customer invoices, not vendor bills, with the columns and titles of that list.
  Or pick a template from Odoo's Export window for the columns.
- **Send me one now** shows what the email looks like, without mailing anyone else.
- **It tells you when it breaks.** After three failures in a row it stops, and the
  owner gets an email that says why.

## Install

1. Take the branch of your Odoo version: `18.0`, `19.0` or `20.0`.
2. Copy the folder `lists_by_email` into a folder of your Odoo's `addons_path`, and
   restart Odoo.
3. Sign in as an administrator, turn on the developer mode, and choose
   **Apps > Update Apps List**.
4. In **Apps**, search for "Lists by Email" and install it.

It needs Odoo's own Discuss app, an outgoing mail server, and no extra Python
packages.

## Use

1. Open any list from a menu, filter it, and choose **Save current search** in the
   search bar.
2. Open **Lists by Email**, press **New** and pick that filter.
3. Choose who gets it and when, and save.
4. Press **Send me one now** to see the result.

## Good to know

- Only employees with Odoo's own **Allow export** right can set up a list or get one.
- Whoever gets a list can press **Stop getting this**.
- The owner sees who a list was prepared for. They don't see how many records someone
  else got, because that can give away something about records they may not see.
- A column that someone has no right to export is left out of their file, and their
  email says so.
- It looks at all companies that the person belongs to. Add the company to your
  filter if you want one.
- A filter's grouping isn't used.
- Save the filter in a list that you opened from a menu. In a list that you opened
  from one record, like the tasks of one project, Odoo often doesn't keep which record
  it was. You then get a message when you save the schedule.
- **Saved in** shows the screen that a filter belongs to. If it isn't there, the filter
  covers every record of its kind, as it does in Odoo's own menus.
- A file has at most 10,000 lines. The email says so when there are more.
- When nothing matches, no email goes out, unless you ask for one.
- Odoo deletes each email and its file once it is sent. If sending fails, both stay in
  Odoo's email queue, where only administrators see them.

## Versions

Tested on Odoo Community 18.0, 19.0 and 20.0, one branch for each.

It has no outside services: no tracking and no calls home.

Licence: LGPL-3.
