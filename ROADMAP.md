# Roadmap

Release timing and breaking changes, for projects building on the API.
Features live in the issue tracker; dates here are estimates.

## Versioning

Semver applies to the HTTP API, config options and env vars, not to Python internals.
Only majors break: minors add, patches fix. Deprecations are announced in a minor and
removed no earlier than the next major.

Exception: an optional feature can be removed in a minor, at the earliest one minor after
its deprecation, if neither clients nor deployments have to change. Its config options
and API parameters are then still accepted but ignored.

## Releases

| Version | Target | Gramps | Breaking changes |
|---|---|---|---|
| 3.27.x | current | 6.0 | none, but a user database migration |
| 3.28.0 | January 2027 | 6.0 | none |
| 3.x | as needed | 6.0 | none |
| 4.0.0 | TBD | 6.1 | removals below |
| 5.0.0 | TBD | 6.2 | TBD |

## Breaking in 4.0

> Note: Depending on the (unknown) release date of Gramps 6.1, these breaking changes may be moved to 5.0 instead.

| Removed | Replacement |
|---|---|
| Unprefixed env vars (`TREE`, `SECRET_KEY`, …) | `GRAMPSWEB_*` |
| `SEARCH_INDEX_DIR` | `SEARCH_INDEX_DB_URI` |
| `EMAIL_USE_TLS` | `EMAIL_USE_SSL` / `EMAIL_USE_STARTTLS`; implicit TLS remains the default |
| `GET /api/token/create_owner/` | `POST` on same endpoint |

A Celery task queue becomes mandatory in production: the server will refuse to start under Gunicorn if `CELERY_CONFIG` is not set. Running without Celery is already unsupported except for development, where it will remain possible with `python -m gramps_webapi run`.

Configuration via the database is removed in 4.0, so that all configuration is in env vars or config files. The `config` table will be dropped, and the `config` API endpoints will return 404.

## Single-tree mode

Multi-tree mode becomes the default for new installations in 4.0
([#885](https://github.com/gramps-project/gramps-web-api/issues/885)).
Existing single-tree deployments keep working without changes. Single-tree mode will be
removed in a later major, once deployments can be migrated automatically.

The `PostgreSQL` backend is deprecated, because it is not compatible with multi-tree mode.
It will be removed together with single-tree mode, not in 4.0. Both the `SharedPostgreSQL`
and `SQLite` backends will continue to be fully supported.
