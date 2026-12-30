"""Tests for the detection of deprecated configuration options."""

from gramps_webapi.api.deprecations import check_deprecations
from gramps_webapi.config import DefaultConfig

DEFAULTS = {
    key: getattr(DefaultConfig, key) for key in dir(DefaultConfig) if key.isupper()
}
# the test package points this default at a temporary file (see tests/__init__.py),
# restore the production default so it doesn't mask a custom SEARCH_INDEX_DIR
DEFAULTS["SEARCH_INDEX_DB_URI"] = ""
# a task queue is required in production, but has no default
DEFAULTS["CELERY_CONFIG"] = {"broker_url": "redis://localhost:6379/0"}


def test_default_config_is_not_deprecated():
    """A deployment that sets nothing but a task queue must not be flagged."""
    assert check_deprecations(DEFAULTS, environ={}) == []


def test_unprefixed_env_var_is_flagged():
    deprecations = check_deprecations(DEFAULTS, environ={"TREE": "My Tree"})
    assert [d["option"] for d in deprecations] == ["TREE"]
    assert deprecations[0]["replacement"] == "GRAMPSWEB_TREE"


def test_prefixed_env_var_is_not_flagged():
    assert check_deprecations(DEFAULTS, environ={"GRAMPSWEB_TREE": "My Tree"}) == []


def test_unprefixed_env_var_is_not_flagged_if_overridden():
    """A leftover unprefixed variable has no effect if the prefixed one is set."""
    environ = {"TREE": "Old Tree", "GRAMPSWEB_TREE": "My Tree"}
    assert check_deprecations(DEFAULTS, environ=environ) == []


def test_customized_search_index_dir_is_flagged():
    config = {**DEFAULTS, "SEARCH_INDEX_DIR": "/data/index"}
    assert [d["option"] for d in check_deprecations(config, environ={})] == [
        "SEARCH_INDEX_DIR"
    ]


def test_deprecations_do_not_disclose_config_values():
    """Deprecations are exposed via the API, so they must only name options."""
    config = {
        **DEFAULTS,
        "SEARCH_INDEX_DIR": "/data/index",
        "DEFAULT_FROM_EMAIL": "gramps@example.com",
    }
    environ = {"POSTGRES_PASSWORD": "s3cret"}
    for deprecation in check_deprecations(config, environ=environ):
        for value in ["/data/index", "gramps@example.com", "s3cret"]:
            assert value not in deprecation["message"], deprecation["option"]


def test_email_use_tls_only_flagged_if_email_configured():
    assert check_deprecations(DEFAULTS, environ={}) == []
    config = {**DEFAULTS, "DEFAULT_FROM_EMAIL": "gramps@example.com"}
    assert [d["option"] for d in check_deprecations(config, environ={})] == [
        "EMAIL_USE_TLS"
    ]


def test_email_use_tls_replacement_depends_on_its_value():
    """`EMAIL_USE_TLS` means implicit TLS, its absence STARTTLS - see #942."""
    config = {**DEFAULTS, "DEFAULT_FROM_EMAIL": "gramps@example.com"}
    assert DefaultConfig.EMAIL_USE_TLS is True
    assert check_deprecations(config, environ={})[0]["replacement"] == "EMAIL_USE_SSL"
    config["EMAIL_USE_TLS"] = False
    assert (
        check_deprecations(config, environ={})[0]["replacement"] == "EMAIL_USE_STARTTLS"
    )


def test_email_use_tls_not_flagged_if_ssl_configured():
    """Setting one of the replacement options is enough to not be flagged."""
    config = {
        **DEFAULTS,
        "DEFAULT_FROM_EMAIL": "gramps@example.com",
        "EMAIL_USE_SSL": True,
    }
    assert check_deprecations(config, environ={}) == []


def test_email_use_tls_flagged_if_sender_stored_in_db():
    """The sender address can be stored in the database rather than the config."""
    stored = {"DEFAULT_FROM_EMAIL": "gramps@example.com"}
    deprecations = check_deprecations(DEFAULTS, environ={}, get_option=stored.get)
    assert [d["option"] for d in deprecations] == ["EMAIL_USE_TLS"]


def test_options_stored_in_db_are_flagged():
    """Removed in 4.0, so each stored option has to move to the environment."""
    deprecations = check_deprecations(
        DEFAULTS, environ={}, db_options=["EMAIL_HOST", "BASE_URL"]
    )
    assert [d["option"] for d in deprecations] == ["BASE_URL", "EMAIL_HOST"]
    assert deprecations[0]["replacement"] == ""
    assert "set `BASE_URL` in the server configuration" in deprecations[0]["message"]


def test_vector_embedding_model_flagged():
    config = {**DEFAULTS, "VECTOR_EMBEDDING_MODEL": "some-model"}
    deprecations = check_deprecations(config, environ={})
    assert [d["option"] for d in deprecations] == ["VECTOR_EMBEDDING_MODEL"]
    assert deprecations[0]["removed_in"] == "3.25.0"


def test_missing_task_queue_flagged():
    config = {**DEFAULTS, "CELERY_CONFIG": {}}
    deprecations = check_deprecations(config, environ={})
    assert [d["option"] for d in deprecations] == ["CELERY_CONFIG"]
    assert deprecations[0]["replacement"] == ""
    assert deprecations[0]["removed_in"] == "4.0.0"


def test_postgresql_tree_backend_flagged():
    deprecations = check_deprecations(DEFAULTS, environ={}, tree_backend="postgresql")
    assert [d["option"] for d in deprecations] == ["PostgreSQL"]
    for backend in ["sqlite", "sharedpostgresql"]:
        assert check_deprecations(DEFAULTS, environ={}, tree_backend=backend) == []
