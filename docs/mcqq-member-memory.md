# Importing member memories from MCQQBridge

Use a separate Afterglow installation for each member. Give each installation its own data directory, relationship identity, API key and listen port. Enable `MCQQ_MEMORY_IMPORT_ENABLED=true` and set `FRIEND_UID` to the opaque `mcqq:<64 hex characters>` identity supplied by MCQQBridge.

The authenticated endpoint `POST /memory/import/mcqq-member` accepts one subject and up to 100 memory summaries per request. Each entry includes a stable SHA-256 identifier, summary text and its original millisecond timestamp. The API checks that the subject is the instance's sole configured friend. Afterglow embeds the summaries with its configured embedding model and writes them as reference notes in the relationship memory table. Stable IDs make retries idempotent.

These notes describe a member's group-chat history. They are summaries, not quotations or speaking-style samples. Export only the intended member's scoped summaries. Keep the OpenID-to-account mapping and any real exports out of source control.
