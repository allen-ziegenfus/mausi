# mausi

A [kitty](https://sw.kovidgoyal.net/kitty/) add-on for working with many
[Claude Code](https://claude.com/claude-code) sessions at once, one per task.

- **Tasks as folders.** Each task is a folder (`~/tasks/T-12/`) with a `TASK.md`
  and whatever files belong to it, in one git repository. Start Claude in the
  folder and the session belongs to the task. The `tasks` command manages them,
  and a generated Markdown overview lets Claude read the whole list.
- **Sessions in kitty tabs.** `mausi` records which Claude sessions are open
  and puts them back into kitty tabs after a restart or reboot.
- **A dashboard in tab 1.** Sessions, with ⏳ on the ones waiting for you;
  pinned and open tasks; a break timer and your active time; notes and
  snippets; a System view with the machine, Docker and Kubernetes. Every
  view's sections, order and row limits are yours to set (`[layout]`, or `!`). Optionally also PRs, Jira, calendar, mail and reminders.
  Five pages on F1–F5 (`v` goes to the next): Now (meetings, Needs you, the
  tickets and PRs waiting on you, Slack and mail), Work (tasks, sessions,
  projects, Jira, PRs), Tasks (each task with its sessions, tickets and PRs)
  System (the machine, Docker and Kubernetes) and Sprints (F5: each sprint
  board's whole active sprint, with its progress and who has what).
- **Notifications that take you there.** When Claude needs you, a desktop
  notification names the tab, and clicking it focuses that tab.
- **A task guard.** If a prompt in one task's session names another task's
  ticket or PR, Claude is asked to point out the mix-up before doing the work.
- **Autosave on close.** When you close a session, mausi resumes it once in the
  background (`claude -p`) to do the save you'd otherwise ask for: notes, tags
  and done on its task, and memories. It skips short sessions, `/clear`, and
  sessions whose last prompt already asked to save. Results go to
  `~/.local/state/mausi/autosave.log`; turn it off with `[autosave] enabled = false`.

Works on Linux and macOS. It's a personal tool that grew over a few months of
daily use, so expect rough edges.

## Install

You need kitty, [uv](https://docs.astral.sh/uv/), `jq`, `git`, `python3` and
Claude Code. uv runs the Python scripts and fetches Python 3.11+ and PyYAML for
them on the first run; nothing is installed into your system Python. The task
guard hook is the exception: it runs on every prompt, so it uses the system
`python3` (any 3.8+, standard library only) to start fast.

Optional, each used when it's there:

| Tool | For |
|---|---|
| `swayidle` (Linux, Wayland) | keyboard/mouse activity for the break timer; without it, gaps between your prompts count |
| `pactl` (Linux) | spotting calls (an app recording from the microphone), so they don't count as breaks |
| `dbus-monitor`, `stdbuf` (Linux) | `[notifications] capture`: the Notifications and Slack sections |
| `wl-copy`/`wl-paste` or `xclip` (Linux) | copying (`c`) and saving the clipboard as a snippet (`b`) |
| `docker`, `kubectl`, `k3d` | the Docker and Kubernetes sections |
| `curl` | ticket titles from Jira (`JIRA_API_USER`, `JIRA_API_TOKEN`) |
| `code` | `tasks code`: a task in VS Code with its worktrees |

```sh
# macOS
brew install uv jq git && brew install --cask kitty
# Arch Linux
sudo pacman -S uv jq git kitty

git clone https://github.com/allen-ziegenfus/mausi ~/mausi
~/mausi/bin/mausi setup
```

There's no installer. `mausi setup` (and plain `mausi`, the first time) offers
what's missing, one yes/no question each:

- **kitty**: one line in `kitty.conf`, `geninclude ~/mausi/kitty/mausi.py`
- **Claude Code**: the mausi plugin, installed from the checkout: the hooks
  (notifications, ⏳ on tabs, the task guard, autosave), a skill that tells Claude how to
  use the task store, and `mausi`/`tasks` on Claude's PATH
- **PATH**: `~/mausi/bin` in your shell profile
- **Status line** (only if Claude Code has none): model, folder, the session's
  task, and how full the context is

Then restart kitty and run `mausi` in it. `git pull` updates everything; in
Claude, `/reload-plugins` or a new session picks the changes up.

Nothing else needs setting up. The config file is optional, `tasks new`
creates the task store, and the dashboard keeps its background helpers running
(the session snapshot and the activity tracker for the break timer). To
remove mausi, delete the lines it added to `kitty.conf` and your shell profile
(each under a `# mausi` comment), remove `statusLine` from
`~/.claude/settings.json` if it points at mausi, and run
`claude plugin uninstall mausi@mausi`.

To use mausi's status line in place of one you already have, set it yourself:
`"statusLine": {"type": "command", "command": "~/mausi/src/mausi-statusline"}`.

Claude Code sends its own terminal notification as well, so you'll get two.
Turn Claude Code's off under `/config` → Notifications.

## Use

```sh
mausi                    # restore the last open sessions into tabs, then show the dashboard
mausi dash               # just the dashboard
mausi-tui                # the same dashboard on Textual (try-out)
mausi snapshot --history # earlier snapshots; mausi --from <file> restores one
mausi setup              # offer the kitty / Claude Code / PATH / status line setup that's missing
mausi mail search WORDS  # your mail, for you and Claude (inbox, search, show ID): the mail skill

tasks new "Try mausi on the Mac" -n "first note"
tasks                    # open tasks
cd "$(tasks path T-1)" && claude
tasks note T-1 "works"
tasks find mac
tasks done T-1
```

In the dashboard, `?` lists the keys. The main ones:

| Key | Does |
|---|---|
| Tab, ←/→ | switch columns |
| j/k, ↑/↓, Enter | move, open (jump to a session's tab, open a link) |
| z | zoom a section to full screen; `/` filters it |
| ! | layout editor: show/hide, reorder and move sections between the views, row limits; changes show at once, w saves |
| Space | show the full text |
| v | task view |
| c | new Claude session in a new tab, primed with the row (task, PR, ticket) |
| t, d, p | new task, done (task, reminder; dismiss a notification), pin to Now |
| n, b | quick note, save the clipboard as a snippet |
| L | log how the work feels (with `[energy] log` set) |
| 1–9, g | go to a tab, tab picker |

In any kitty window, Alt-1…Alt-0 switch tabs and Alt-g opens the tab picker
(on macOS the left Option key works as Alt).

## Configure

Everything is in `~/.config/mausi/config.toml`; see
[`config.example.toml`](config.example.toml) for all keys. Common ones:

```toml
[tasks]
prefix = "T"             # task ids; pick a prefix no Jira project uses
worktrees = "~/src"      # link <repo>-<TICKET> git worktrees into each task's code/

[dash]
list_sections = ["Now", "In progress"]
hide_tasks = ["private"]

[energy]
log = "~/notes/energy.md"
```

### Optional extensions

Each of these is off until you configure it:

- **`[board] url`**: a local HTTP service serving `/api/dash.json` with your
  PRs and Jira issues. It adds the PR and Jira sections. mausi doesn't include
  a board; the shape it expects is in `mausi-dash` (`pr_lines`, `jira_lines`,
  `board_lines`). Sections whose key the board doesn't send stay hidden.
- **`[board] command`**: instead of a URL, a command that prints the same JSON
  (`<command> [--refresh] [pr/<owner>/<repo>/<n>]`), run every 3 minutes. mausi
  ships one for GitHub, no server needed: `bin/mausi-github --repo me/app
  --project me/1` lists the open PRs in those repos and, in Boards, the moving items on
  the GitHub Projects (all statuses but the first and last, or `--status`), via `gh`.
  `bin/mausi-todos FILE...` shows TODO files the same way: each file's open
  items under their headings (Enter opens the file at the item). `command` can
  be a list; the commands' output is merged.
- **`[standup]`**: a board in the board's `boards` may name its standup
  meeting (`"standup"`: part of the meeting's title), with `"digest"` lines
  about itself and `"refs"` (its ticket keys). With `enabled = true`,
  `lead_minutes` before that meeting `mausi-standup` has Claude draft what to
  say (done / next / blocked) from the board, the task notes since the last
  standup and your PRs, or a plain "you have no update" when there's nothing;
  it shows as Standup in Now (Enter copies). `mausi-standup --board NAME`
  drafts one now; add `--since 2026-11-25T11:00` (or `3d`) when meetings moved
  or were skipped, and `--task ID` to count a task as the board's work. A
  board's `"keywords"` do that for every task carrying one of them.
- **`[projects]`**: folders you work on often, in named groups
  (`personal = ["~/src/app", "~/src/tools-*", "~/src/{a,b}"]`). Adds the Projects
  section to Now: each folder's git state (branch, uncommitted changes, last
  commit), its worktrees and the open tasks linked to it (`repos:` or
  `code/`). It lists the ones without a session (Sessions has the rest); z
  shows all. Enter goes to the folder's session, or starts Claude there in a
  new tab, continuing its last conversation; s opens a shell. Plain folders
  work too, without the git part.
  Parts of a monorepo are projects of their own with a table:
  `work = [{repo = "~/src/mono", parts = ["services/api", "web/*"]}]` (add
  `base = ["main", "release"]` when worktrees start from other branches than
  the main checkout's). Each part
  shows the changes and last commit under its folder only; its worktrees are
  the repo's checkouts that changed something there (uncommitted, or in a
  commit of their own, not one from the main branch), each opened at the
  same folder; its tasks are those linked to that folder, or to a worktree
  that changed it.
- **`[commands] calendar`**: a command that prints today's meetings as JSON:
  `{"events": [{"title", "start": "YYYY-MM-DDTHH:MM", "end", "allday", "location", "meet"}], "synced": "…"}`.
  It gets an optional `YYYY-MM-DD` argument for another day. Adds the Today section and meeting reminders.
  An event can also have `"attendees"`, a list of names: Enter on it then shows them, and Enter again joins.
  On macOS, `bin/mausi-calendar` covers every Calendar.app account; it needs an `events` command
  (EventKit events as JSON) at `~/.local/bin/events`, which isn't part of mausi.
- **`[commands] mail`**: a command that prints the Inbox as JSON
  (`{"unread": [...], "messages": [...]}`; see `mail_lines` in `mausi-dash`).
  `mail_open` opens one. `bin/mausi-mail --host imap.example.com --user
  me@example.com --password-cmd "<command>"` reads the Inbox over IMAP
  (read-only); the command prints the password (a keychain or password manager).
  Where an account allows no app passwords (Gmail, Microsoft 365), give
  `--token-cmd "<command>"` instead: it prints an OAuth2 access token, e.g. one
  from GNOME Online Accounts, and `--user-cmd` can print the user name.
  With `[mail] viewer = true`, Enter on a mail opens it in a box over the
  dashboard, as text, `d` moves it to the trash and `A` to the
  server's Archive folder (made if there's none); the zoomed Mail section
  shows the selected mail's text below the list. The mail command must take
  `--raw ID`, `--delete ID` and `--archive ID`, as `mausi-mail` does. With `[mail] render`, a
  command that turns an HTML file into a PNG (the contract is in
  `bin/mausi-mail-view`), `h` shows the mail rendered with kitty's graphics,
  `i` with its remote images, and `f` full screen. `s` saves the mail as a PDF,
  with its attachments next to it, to `[mail] save_dir` (default `~/Downloads`);
  a render command that prints no PDFs gives a PNG, and without one it's the text.
  `l` lists the mail's trusted links and a number opens one: https links to the
  sender's own site, in a mail whose sender the mail server verified (DMARC).
  That needs `[mail] auth_server`, the name your server puts first in a mail's
  top `Authentication-Results` header (`H` shows it), such as `mx.example.com`.
  `[mail] link_sites = ["example.com"]` trusts more sites, such as a company's
  second domain.
  `x` (or `mausi mail cleanup`) lists the Inbox by sender, from the local copy
  (`--maildir`), to move a sender's mails to the trash in one go; on a
  mail it starts with that sender's mails, in every folder. People you've
  written to are hidden, and starred mails and those whose subject looks like a
  receipt, statement or contract are kept, unless you say otherwise.
  In the zoomed Mail section, Enter after `/` searches every folder on the
  server (the mail command's `--search WORDS`).
- **`[mail] sync`**: a command the collector runs every 5 minutes (and after
  a delete) to keep a local copy of the mail. `mausi-mail
  --local <command>` then searches and reads from it at once, older archives
  too, and goes to the server when the copy isn't there; the command's
  contract (search, file) is in `bin/mausi-mail`.
- **`[commands] reminders`**: a command that prints open reminders or to-dos
  from any app as JSON, `{"items": [{"id", "title", "group", "due", "priority",
  "note", "url"}]}` (`due` is `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM`, local, or
  empty; `priority` is `high`, `medium`, `low` or empty), and marks one done
  with `--complete ID`; a list of commands is merged (R adds with the first). Adds the Reminders section to Now (overdue and due
  today; z shows all of them, d marks one done, R adds one with
  `--add TITLE [--group G] [--due YYYY-MM-DD]`). Triage sees none of it unless
  the command also prints `"digest": ["line", ...]` (and a `"digest_title"`):
  those lines go to Claude as they are, so the command picks what it reads.
- **`[commands] worktree`**: creates or opens a ticket's worktree (`w` key).
- **`[sections.<name>]`**: your own section from any command that prints
  items in the reminders format, plus an optional `"detail"` per item (shown
  after the title) and `"error"` at the top. Enter opens an item's `url`, `i`
  shows it, z zooms (grouped by `group`), and d runs `done` with `{id}` filled
  in (left out: d does nothing). The most urgent come first: `priority`, then
  `due`. `triage = true` hands the items to triage (or the command's own
  `digest`, if it prints one). `[layout]` places it; otherwise it goes at the
  end of Work. With `sort = "given"` the rows stay in the command's order
  (zoomed, grouped in that order). An item with `"more": true` shows only
  zoomed, and one with `"bg": "#rrggbb"` has its title on that colour.

  ```toml
  [sections.charges]
  title = "Charges"
  command = "~/bin/charges --items"
  every = 3600                  # seconds between runs (default 300)
  done = "~/bin/charges --ack {id}"
  triage = true
  ```

  With `folder` in place of `command`, it's a second Mail section for that mail
  folder, with the same keys, preview and mail box. It runs `[commands] mail`
  with `--folder` and `--days`, as `mausi-mail` takes them. Its mails don't go
  to triage, unless `links = true`: then triage looks through them (sender,
  subject, the links' text and site) for the Links section. Links shows what is
  worth opening in new mail (a statement, a bill, a document to sign), from the
  unread Inbox and these folders, trusted links only: Enter opens, `d` is done.

  ```toml
  [sections.orders]
  folder = "INBOX/Orders"
  days = 7                      # default 14
  ```
- **`[notifications] capture = true`** (Linux): the dashboard runs
  `mausi-notif-capture`, which logs every desktop notification from D-Bus, for
  the Notifications and Slack sections.

## How it fits together

| Piece | What it does |
|---|---|
| `bin/` | the commands: `mausi`, `tasks`, `mausi-tui`; everything else is in `src/` |
| `src/mausi_tasks.py` | the task store, behind `tasks` |
| `src/mausi_sessions.py` | session snapshots: `mausi` restores from them |
| `src/mausi-dash`, `src/mausi_taskview.py` | the dashboard and its task view; every minute it also writes the session snapshot and keeps the helpers below running |
| `bin/mausi-tui` | the dashboard drawn with [Textual](https://textual.textualize.io/); it runs `mausi-dash`'s code for data and keys |
| `src/mausi_common.py`, `src/mausi_setup.py` | config and paths; `mausi setup` |
| `src/mausi-hook`, `src/mausi-mark` | Claude Code hooks: notification and ⏳ on the tab |
| `src/mausi-guard` | Claude Code hook: the task guard |
| `src/mausi-activity` | keyboard/mouse activity for the break timer (swayidle on Linux, HIDIdleTime on macOS) |
| `src/mausi-notif-capture` | logs desktop notifications from D-Bus (Linux, `[notifications] capture`) |
| `src/mausi-break` | the full-screen break and meeting reminder |
| `src/mausi-statusline` | Claude Code status line: model, folder, task, context bar |
| `src/mausi-open`, `protocols/` | opens links; on COSMIC it brings the browser to the front (Wayland protocol files, MIT-style licensed, notices inside) |

Design notes, the files mausi keeps, and gotchas are in
[`docs/NOTES.md`](docs/NOTES.md).

The dashboard starts itself again when its code (`src/`, `bin/`) or `config.toml`
changes, in the same view, once the files have settled and compile.

Open sessions come from Claude Code's own records in `~/.claude/sessions/`.
Sessions running outside kitty (Terminal, VS Code) are listed too, marked
"in Terminal" and without a tab number. Enter on one moves it into kitty: after
you confirm (and optionally name a task for it), mausi quits it there and resumes
it in a new tab, only once the old process has exited.
Notifications use kitty's notification protocol, so they work the same on
both platforms.

## License

MIT
