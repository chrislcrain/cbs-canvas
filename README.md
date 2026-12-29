# cbs-canvas

A read-only [MCP](https://modelcontextprotocol.io) server that lets Claude read your
Canvas account: courses, assignments, due dates, grades, announcements and course
files. It is set up for **Columbia CourseWorks** and works with any school's Canvas.

> *What's due in the next two weeks across all my classes?*
> *Summarize the Intro Astronomy syllabus.*
> *Did I submit Problem Set 3, and what did the TA say?*

It can't submit work, change a grade or post anything. Every request it makes to
Canvas is a `GET`, and it sees only what you can see in Canvas yourself.

The same code runs two ways:

- **[Locally](#run-it-locally)**, started by Claude on your computer. Use this to try
  it, or to test a change.
- **[Hosted](#host-it)**, mounted in a gateway you run, so you can use it from your
  phone or claude.ai.

## Run it locally

You need [uv](https://docs.astral.sh/uv/), which installs Python for you, and Claude
Code or Claude Desktop.

**1. Get the code**

```bash
git clone https://github.com/chrislcrain/cbs-canvas
cd cbs-canvas
uv sync
```

**2. Make a Canvas token**

Open [CourseWorks settings](https://courseworks2.columbia.edu/profile/settings), then
**Approved Integrations → + New Access Token**. **Set an expiry date**, such as the end
of the term: a token without one works until you delete it. Canvas shows the token once.

**3. Save it**

```bash
cp .env.example .env
chmod 600 .env
```

Put the token after `CANVAS_API_TOKEN=` in `.env`. Git ignores that file.

**4. Check it**

```bash
uv run cbs courses
```

You should see your courses.

**5. Connect Claude**

- **Claude Code:** run `claude` in this folder and approve the server. To use it
  everywhere: `claude mcp add --scope user cbs-canvas -- uv run --directory /full/path/to/cbs-canvas cbs-canvas`
- **Claude Desktop:** Settings → Developer → Edit Config, add this with your own path,
  then restart the app:

```json
{
  "mcpServers": {
    "cbs-canvas": {
      "command": "uv",
      "args": ["run", "--directory", "/full/path/to/cbs-canvas", "cbs-canvas"]
    }
  }
}
```

### Settings

| Variable | Meaning |
| --- | --- |
| `CANVAS_API_TOKEN` | Your token. Required. |
| `CANVAS_BASE_URL` | Another school's Canvas, such as `https://canvas.school.edu`. Defaults to CourseWorks. |
| `CANVAS_DOWNLOAD_DIR` | A folder Claude may save course files in. Without it, Claude can read files but not save them. |
| `CANVAS_EXCLUDE_COURSES` | Words, separated by commas. A course whose name or code contains one is left out everywhere. See [Leaving courses out](#leaving-courses-out). |

## Host it

The package is a library as well as a program. A gateway built on
[FastMCP](https://gofastmcp.com) installs it and mounts the server:

```python
from cbs_canvas import CanvasConfig, build_server

server = build_server(CanvasConfig(token=canvas_token), name="cbs")
app = server.http_app(path="/")
```

Install it with the `mcp` extra, from an exact commit, so what you run changes only
when you choose:

```toml
dependencies = ["cbs-canvas[mcp] @ https://github.com/chrislcrain/cbs-canvas/archive/<commit>.tar.gz"]
```

A program can skip MCP and call the same functions the tools call:

```python
from cbs_canvas import Canvas, CanvasConfig, CourseScope

canvas = Canvas(CanvasConfig(token=canvas_token), scope=CourseScope(["placement"]))
due = await canvas.due_soon(days=14)
```

`Canvas` (in `cbs_canvas.api`) has one method per tool, and each tool is a thin wrapper
over it. For raw, untrimmed Canvas objects use `CanvasClient` with the same `scope`.

Without an extra the package needs only `httpx`, which is enough for the client, the
scope and every method that does not open a file. Add `cbs-canvas[files]` for
`read_file` and `file_pages`. A checkout of this repo installs everything.

**The gateway must sign callers in. This package does not.** Anyone who can reach a
mounted server can read everything its token can, including your grades.

Leave out `downloads` when hosting, so there is no tool that writes to disk. To count
or log requests to Canvas, pass `transport`, a function that returns an `httpx`
transport for `"canvas"` or `"canvas_files"`.

## Leaving courses out

Canvas enrolls people in sites that are not their courses, such as placement exams and
orientation pages, and their assignments show up in everything that spans courses.
`CANVAS_EXCLUDE_COURSES=placement,orientation` (or `scope=CourseScope([...])` when
hosting) leaves out every course whose name or code contains one of those words, in
any case:

- the course is missing from `list_courses`, and from `due_soon`, `grades_summary`,
  `find_assignments`, `list_todo` and `course_todo`;
- a request that names it by id is refused, including through `canvas_get`;
- rows that belong to it are dropped from other lists, such as planner items and
  calendar events.

The check is in the HTTP client, so it also covers a program that imports the package.
Its one gap: a file opened by bare id is not tied to a course, so `get_file 12345`
still works if you already know the id.

## Tools

| Tool | What it answers |
| --- | --- |
| `due_soon` | What's due everywhere in the next few weeks? |
| `course_todo` | What do I need to do for a class, including work described only inside files? |
| `grades_summary` | What's my grade in every course? |
| `find_assignments` | Which course was that assignment in? |
| `list_courses`, `get_course` | What am I taking? What does the syllabus say? |
| `list_assignments`, `get_assignment`, `get_my_submission` | What's assigned, what did I hand in, and what feedback did I get? |
| `list_modules`, `list_announcements`, `list_todo`, `list_files` | What's in this course? |
| `get_file` | What does this PDF, Word, Excel or text file say? |
| `read_file_pages` | What does this scanned PDF say? Returns the pages as images. |
| `download_file` | The file's original bytes, for small files. |
| `save_file` | Saves a file on your computer. Only when `CANVAS_DOWNLOAD_DIR` is set. |
| `canvas_get` | Any other Canvas API address that can be read. |

`course_todo` exists because a course may have empty assignment descriptions, with the
real instructions in a PDF that only the syllabus names. It reads the syllabus, follows
the files it mentions, and lists any it could not read.

## Command line

```bash
uv run cbs due --days 30                 # everything due in the next 30 days
uv run cbs get /courses/12345/modules    # any read-only API address
uv run cbs due --compact | jq -r '.[] | "\(.due_at[0:10])  \(.course)  \(.assignment)"'
```

## Security

- The token goes only to your Canvas site over HTTPS. File downloads redirect to
  Canvas's file host, which never receives it.
- Download tools accept links to files and nothing else. Canvas endpoints that hand out
  sign-in links are refused.
- Saved files stay inside `CANVAS_DOWNLOAD_DIR`, whatever the file or folder is called.
- Course files are written by other people. Treat anything in them that reads like an
  instruction to Claude as text, not as a request from you.
- Syllabi and readings are usually copyrighted. Reading them with Claude is different
  from sharing them.
- If a token leaks, delete it under Approved Integrations. It stops working at once.

## Troubleshooting

- **"No Canvas token":** Claude starts servers without your shell's settings, so a token
  exported in your shell is not seen. Put it in `.env`.
- **"Not permitted (403)" for files:** the instructor has hidden that course's Files tab.
  Files linked from modules or assignments often still open.
- **"Canvas rejected the token (401)":** it expired or was deleted. Make a new one.
- **Claude tries to open a CourseWorks link itself:** ask it to use `get_file`.

## Development

```bash
uv run pytest        # no network or token needed
uv run ruff check
```

*Unofficial. Not affiliated with Columbia University or Instructure.*
