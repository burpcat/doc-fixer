# doc-fixer

Edit the text of a PDF in your browser without changing anything else about it.

- Edited text uses the PDF's **own embedded font**, at the same position, size and colour.
- Only the text you edit is touched. Images, lines and other text stay as they were.
- The saved file has the **same metadata** as the original (title, author, dates, XMP), byte for byte.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Usage

```sh
.venv/bin/python pdf_editor.py path/to/file.pdf   # or leave out the file and use "Open PDF…"
```

Your browser opens at `http://127.0.0.1:8765/`.

1. Click any text to edit it. **Enter** saves, **Esc** cancels.
2. Click **Download edited PDF** to get `<name>-edited.pdf`.

The original file is never modified.

## How it works

- The editor removes only the edited text, then redraws the new text using the PDF's existing font, so no new font is ever embedded.
- Before saving an edit, it checks that every character really exists in the embedded font.
- The output is the original file with the changes appended (an incremental update), so everything else, metadata included, stays the same.

## Limitations

- **Characters missing from the font are refused.** PDFs usually embed only the characters the document already uses. If you type one that isn't there, you get an error naming it, rather than a wrong or blank character.
- **No reflow.** Text is edited where it sits; longer text doesn't push the rest of the line or paragraph along.
- **Not supported:** password-protected PDFs, and fonts with no character map or with Asian-language encodings.

## Test

```sh
.venv/bin/python test_pdf_editor.py [extra.pdf ...]
```

Builds test PDFs, edits them, and checks that fonts, neighbouring text, graphics and metadata are unchanged. Any PDFs you pass get a quick smoke test too.
