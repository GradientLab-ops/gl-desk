# GL Desk

Gradient Lab's lead, planning and reminder app. It uses Django and runs on your computer.
The data lives in Supabase when `DATABASE_URL` is set in `.env`, otherwise in the file `db.sqlite3`.

## Start it

Run this in PyCharm's terminal, in this folder, and leave it open:

    bin/python manage.py start

Open http://localhost:8000. This one command updates the database (after making a backup), runs the
app and sends the reminders. Press Ctrl+C to stop. Reminders go out only while it runs and the
computer is awake.

On another computer, run `bin/python -m pip install -r requirements.txt` first. With an empty
database, run `bin/python manage.py createsuperuser` in a second terminal to make the Super Admin.

### Look around with sample data

This uses a separate database, so your own data is not touched:

    DATABASE_URL= DATABASE_PATH=sample.sqlite3 BACKUP_DIR=sample-backups bin/python manage.py migrate
    DATABASE_URL= DATABASE_PATH=sample.sqlite3 BACKUP_DIR=sample-backups bin/python manage.py demo
    DATABASE_URL= DATABASE_PATH=sample.sqlite3 BACKUP_DIR=sample-backups bin/python manage.py start --port 8001

`demo` prints the sample emails. Their password is at the top of `desk/management/commands/demo.py`.
Keep the empty `DATABASE_URL=` at the start, otherwise the commands use your real data. Delete `sample.sqlite3` and `sample-backups` when you are done.

## Add people

Settings > People > Add a person. Use the company email and pick one or more roles. You get an
invitation link to send them; they choose their own password with it. It works once, for three days.
While the app runs only on your computer, the links open only on your computer.

| Role | Can do |
| --- | --- |
| Super Admin | Everything, including people, pipelines, the audit log, deleted leads and backups |
| Director | See everything, answer meeting requests, export |
| Manager | Their own leads and plans, and those of people who have them set as manager |
| Employee | Their own leads, and leads shared with them |
| Consultant | The same as an employee, but never sees deal values |
| Trainer | Their sessions, and a read-only view of the linked leads |

Remove access on the person's page. It works at once, and you choose who takes over their open leads.

Anyone can turn on two-step sign-in from their own menu > Security. The Super Admin and directors should.
If someone loses their phone, reset it on their page in Settings.

## Working faster

- Press `/` anywhere (or Cmd+K, Ctrl+K) to search. Use the arrow keys and Enter to open a result.
- On the leads page, choose some filters, then "Save this view". Saved views are yours alone.
- On My Day, "Postpone" moves a follow-up to tomorrow, three days from now or next week.
- On a lead, click a stage to move it there. Won, Lost and On hold ask for a few details first.
- My Day lists past meetings that are still open under "Wrap up". Close them there.
- A task from a scrum call is already set to the person named in its brackets. Check the name, then add it.
- A college's page shows other colleges nearby, for the same trip.
- Each board column shows its total value in rupees. Set the exchange rates in Settings > Scoring and rates.

## Keep the colleges up to date

Colleges > Sync the spreadsheet (Super Admin and directors). Upload the .xlsx file, check what is new and
what changes, then save. Do the same whenever the sheet changes.

- The app reads the sheet with the most columns that has a "Unique College ID" column, so keep those IDs. A known
  ID is updated and a new one is added. Nothing is deleted, and leads are never touched.
- Columns are recognised by their number, such as "13. District". New columns show up on the college's page.
- The score and priority are worked out from the S1 to S8 points with the sheet's own formula.
- "Start lead" on a college fills in a new lead. Everyone sees "Already a lead" from then on.

## Trainers

Trainers in the menu is the directory of outside trainers: skills, phone, availability and who is a backup.
Everyone who works on leads can use it. Only managers, directors and the Super Admin see rates and can remove someone.
To book an outside trainer for a session, they still need an account with the Trainer role.

## Ask questions in plain language

The Ask button at the top opens an assistant that answers from the live data: leads, meetings, sessions,
plans, reports and contacts. It can also brief you on your day, summarise a lead and draft messages.

1. Make a key at https://openrouter.ai/settings/keys. Set a credit limit on it there if you like.
2. Open `.env` in this folder (copy `.env.example` to `.env` if there is none) and paste the key after `OPENROUTER_API_KEY=`.
   Never share or commit `.env`.
3. Stop the app and start it again. Settings > System shows "AI assistant: Set up".

Good to know:

- Everyone gets answers only from what they may already see. Consultants never get deal values.
- It only reads. It cannot add, change or delete anything.
- Each question, and the records needed to answer it, are sent to OpenRouter and the company that runs
  the model. GL Desk asks OpenRouter to use only providers that do not train on the data.
- Conversations are not stored in GL Desk. They stay in the browser tab until it is closed or the person signs out.
- To use another model, put its name after `OPENROUTER_MODEL=`. It must support tools.

## Scrum notes from Google Meet

Scrum Call Updates shows each day's summary, key points, decisions and tasks. New notes arrive as drafts that only
the Super Admin sees; the team sees them after "Confirm and share". Anyone can add an item to their own
calendar for tomorrow, or ask someone else, who has to accept first. The transcript stays with the Super Admin.
Every day is kept as its own card. Open one to see everything from that call. The Super Admin can delete a day for good;
its files in Drive stay there and are not read again.

With an OpenRouter key set (see above), AI turns the notes into a summary, key points, decisions and tasks, using the
same model and privacy setting as the assistant. It is told to leave out deal values, but check. "Break down with AI" on a
call's edit page does it again. Without a key, or if the AI fails, the notes are split by their own headings.

To connect it once, signed in to Google as the account that hosts the scrum:

1. Open https://console.cloud.google.com/projectcreate and make a project called GL Desk, inside your organisation.
2. Open https://console.cloud.google.com/apis/library/drive.googleapis.com and press Enable.
3. Open https://console.cloud.google.com/auth/overview, press Get started, and choose **Internal** as the audience.
4. Open https://console.cloud.google.com/auth/clients, press Create client, and choose **Desktop app**. Copy the client ID
   and the client secret into `.env` as `GOOGLE_CLIENT_ID=` and `GOOGLE_CLIENT_SECRET=`. Never share them.
5. In Google Drive, open "Google Meet", then the scrum's own folder. Paste its address into `.env` as `SCRUM_FOLDER=`.
6. Run `bin/python manage.py connect_drive`, choose the same account and press Allow. It lists the notes it can see.
7. Stop the app and start it again.

GL Desk asks only to read files made by Google Meet, not the rest of the Drive, and looks only in that folder.
It checks every five minutes while it runs. Until it is connected, use "Add notes" on the page.

## Send real emails

Until this is set up, emails are printed in the terminal. Alerts inside the app always work.

1. Copy `.env.example` to `.env`.
2. Fill in `EMAIL_HOST` and `EMAIL_PASSWORD` for admin@gradientlab.in. Use an app password if your
   provider has them. Never share or commit `.env`.
3. Stop the app and start it again.

Every email is listed under Settings > Email log, where a failed one can be sent again.

## Reminders

| What | When |
| --- | --- |
| Daily plan, with overdue items | 9:00 in each person's time zone |
| Follow-up due | 15 minutes before |
| Overdue by 2 working days, or 14 days without activity | 9:00, to the manager |
| Session | 7 days, 1 day and 2 hours before |
| Meeting | 1 day and 30 minutes before |
| No answer to an invitation | After 24 hours, to the organiser |
| Plan not closed | 18:30 |

Bookings, changes and cancellations are announced straight away and ignore quiet hours.

## Backups

The app saves a copy each day in `backups/` and keeps the last 30, with attached files in
`backups/media`. "Back up now" is under Settings > System. These copies are on the same disk, so copy
the folder somewhere else now and then.

To restore a `.json` copy (made while the data is in Supabase): stop the app, point `DATABASE_URL` in `.env`
at a new, empty database, then run these and start the app:

    bin/python manage.py migrate
    bin/python manage.py loaddata backups/<the copy>.json

To restore a `.sqlite3` copy: stop the app, rename `db.sqlite3`, copy the backup to `db.sqlite3`, and start
the app. If attached files are missing too, copy `backups/media` to `media`.

## Not built

- WhatsApp, browser push, and automatic messages to clients
- The PDF's later ideas: AI help, proposals, invoices, and leads from the website

## Run it on a server

GL Desk must run all the time for reminders to go out, so it needs a small always-on Linux server,
not a serverless host such as Vercel's free plan. On an Ubuntu server, as the user `ubuntu`:

    git clone <your GitHub repo> ~/gl-desk && cd ~/gl-desk
    python3 -m venv . && bin/python -m pip install -r requirements.txt
    nano .env    # BASE_URL=https://desk.gradientlab.in, ALLOWED_HOSTS=desk.gradientlab.in, DATABASE_URL, keys
    sudo cp deploy/gldesk.service /etc/systemd/system/ && sudo systemctl enable --now gldesk
    sudo apt install -y caddy && sudo cp deploy/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy

To update later: `git pull && sudo systemctl restart gldesk`.

## Code

- `desk/models.py`: the data, and who can see what
- `desk/services.py`: rules for leads, bookings, duplicates and the target score
- `desk/reminders.py`: every timed reminder
- `desk/reports.py`: the numbers on the dashboards
- `desk/views/`: the pages, one file per area
- `desk/scrum.py`: the scrum notes from Google Meet
- `desk/tests.py`: run with `DATABASE_URL= bin/python manage.py test`, which keeps the tests off Supabase
- Errors are written to `logs/gldesk.log`
