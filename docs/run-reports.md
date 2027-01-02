# Optional private run reports

Reporting is disabled by default. Set ARGUS_REPORT_DIR in the trusted runner environment to an existing, absolute, private directory outside the checkout. Use a local directory with restricted access. Only the runner should be able to write it. Never expose it as a public build artifact. No new network calls or database are required.

Each GitHub review gets a unique version 1 JSON file. A private temporary file replaces the record atomically at startup, when the checklist is known and on exit. Failed writes warn without changing the verdict. Retain an independent job index to detect missing reports. Generate a unique, random 32-character lowercase hex ARGUS_ATTEMPT_KEY for each invocation in that index and pass it to the job. The record includes attemptKey for correlation. Its own file ID remains unique across retries. A terminated process may leave a running checkpoint. Transfer only validated final or checkpoint JSON files through an approved private channel. Retention and transfer are up to the operator.

The record includes the repository and pull request, revision and comparison when known, timestamps, scope, expected checks, observed steps, delivery and review identity. The model configured for checks or curation can differ from the model named in a reply. A captured model name is what the client returned. It does not prove a particular underlying inference provider. Model settings must use public model identifiers only.

Counts on checks precede curation. An invalid response is distinguished from a valid empty list even when the review pipeline continues. Fixed rules have no model. Supporting context reductions are distinct from missing changes. Findings include categories and confidence, never raw finding text, code or file paths. A review of tests is not a test run. The reporter does not run a test suite or infer whether an issue was fixed.

Run pytest tests/test_reporting.py for an offline command-level check with stand-ins at the GitHub and model boundaries.

For a skipped duplicate post, unpostedVerdict is the local verdict on this attempt. It does not prove a new review was published or confirm the verdict on an earlier revision. An interrupted step is failed with a cancellation reason. Project checks have numbered labels in configuration order to avoid exposing file names.
