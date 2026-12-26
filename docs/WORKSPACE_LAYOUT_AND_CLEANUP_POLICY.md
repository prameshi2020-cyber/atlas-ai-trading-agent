# ATLAS Workspace Layout and Cleanup Policy

## VS Code workspace

Open ATLAS-Research.code-workspace to work across four roots without moving any project:
- ATLAS Core: main application, market research, knowledge registry, docs, and tests.
- ATLAS Lab: isolated historical research and stress/ledger experiments.
- ATLAS Intelligence Lab: independent advisory/analytics research environment.
- Atomic Risk-State Engine: isolated risk-state prototype; not imported into the ATLAS runtime.

The workspace hides generated cache/coverage/virtual-environment folders from Explorer and excludes local databases and logs from global search. It does not delete or relocate those files.

## Cleanup performed

Removed only reproducible Python bytecode and pytest scratch/cache directories from ATLAS, selected ATLAS Lab test caches, and the isolated atomic-risk-state-engine workspace. Python virtual-environment packages and executables were preserved; only generated __pycache__ folders within the virtual environment were removed and can be regenerated automatically.

Preserved intentionally:
- .env and all local configuration/secrets;
- data/ and all database files;
- virtual-environment contents;
- logs, reports, historical lab results, audit_backups, dist, htmlcov, test-artifacts, and task_backups;
- all source files, tests, research documents, and project ZIP archives.

No experimental lab, report, backup, database, or source-code folder was deleted. The three external projects remain in their original locations.

## Extension setup

The machine already has Python, Pylance, Ruff, GitLens, and Even Better TOML installed. The workspace recommends these existing extensions. No additional extension download is currently required.
