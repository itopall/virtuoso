# 0001: Incremental package boundary and `.ai` v1 metadata

The existing root entrypoints remain the compatibility surface while reusable
implementation moves into the `virtuoso` package. Standard-library dataclasses
are used to avoid a new domain-model dependency.

Existing `.ai` Markdown and JSONL files are treated as schema v0. An optional
`meta.json` identifies schema v1 and is created without rewriting legacy files.
This keeps current project history readable and makes later migrations explicit.
