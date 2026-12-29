# Reporting a security issue

Use **Security > Report a vulnerability** on GitHub if available. Otherwise,
ask the maintainer for a private channel in an issue without technical details.
Do not post sensitive data or a working reproduction publicly.

Include the commit, OS, steps with synthetic inputs, expected behavior and
what happened instead. Report against the default branch.

## Data boundaries

Only run trusted batches and rebuild exports from your own verdicts. The
exporter reads local trace paths from JSONL. Live research contacts third
parties and sends page text to the configured model. Use a separate working
directory with network access limited to public sites. Never include private
URLs, credentials, event labels, cache contents or raw run logs in a report.
Treat CSV fields as untrusted text when importing into a spreadsheet.
