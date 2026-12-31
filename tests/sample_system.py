"""A small system for core tests: a library.

`LIBRARY` is data only. `LIBRARY_APP` adds the scripted model and the prepared records of `sample_app.py`.
"""

from __future__ import annotations

from dataclasses import replace

from incident_agent.shared.system import UNKNOWN_CAUSE, Action, FollowUp, KnownAlert, Playbook, System


def _action(effect: str, target: str = "") -> Action:
    # The library changes at once, so a wrong repair must not hold a test for the default of minutes.
    return Action(effect, target, settle_seconds=0.05)


def _alert(fault: str, service: str, name: str, metric: str, threshold: str) -> KnownAlert:
    return KnownAlert(task_id=f"sample-{fault}", service=service, alert_name=name, metric=metric, threshold=threshold)


LIBRARY = System(
    name="library",
    services=("catalog", "loans", "records", "index"),
    dependencies=(("catalog", "loans", "http"), ("catalog", "index", "search"), ("catalog", "records", "sql")),
    notes=(
        {"id": "note-index", "service": "catalog", "cause": "stale index", "notes": "Searches were slow after an import."},
        {"id": "note-loans", "service": "loans", "cause": "bad release", "notes": "Loans failed after a release."},
    ),
    known_alerts={
        "stale-index-after-release": _alert(
            "stale-index-after-release", "catalog", "CatalogSlow", "catalog_p95_ms", "catalog_p95_ms > 200"
        ),
        "short-loans-timeout": _alert(
            "short-loans-timeout", "catalog", "CatalogTimeouts", "catalog_error_ratio", "catalog_error_ratio > 0.2"
        ),
        "held-records": _alert(
            "held-records", "catalog", "CatalogRecordsHeld", "catalog_p95_ms and catalog_error_ratio",
            "catalog_p95_ms > 200 and catalog_error_ratio > 0.2",
        ),
        "bad-loans-release": _alert(
            "bad-loans-release", "loans", "LoansFailing", "loans_error_ratio", "loans_error_ratio > 0.2"
        ),
    },
    cause_categories=("stale_index", "short_timeout", "held_records", "bad_release", UNKNOWN_CAUSE),
    actions={
        "restore_version": _action("Return {service} to its previous version."),
        "restore_timeout": _action("Restore the previous loans timeout of {service}.", target="catalog"),
        "restart_service": _action("Restart {service}."),
        "add_copy": _action("Add one copy of {service}."),
        "switch_search": _action("Switch the new search on or off.", target="catalog"),
        "clear_index": _action("Empty the search index.", target="index"),
        "rebuild_index": _action("Build the search index again.", target="index"),
        "release_records": _action("Release the records that are held.", target="records"),
    },
    playbooks={
        ("catalog", "stale_index"): Playbook("restore_version", "catalog"),
        ("index", "stale_index"): Playbook("restore_version", "catalog"),
        ("catalog", "short_timeout"): Playbook("restore_timeout", "catalog"),
        ("catalog", "held_records"): Playbook("release_records", "records"),
        ("records", "held_records"): Playbook("release_records", "records"),
        ("loans", "bad_release"): Playbook("restore_version", "loans"),
        ("catalog", "bad_release"): Playbook("restore_version", "catalog"),
    },
    follow_ups=(
        FollowUp(
            after=Playbook("restore_version", "catalog"),
            run=Playbook("rebuild_index", "catalog"),
            needed_when_false="index_fresh",
        ),
    ),
    health_services=("catalog", "loans", "records"),
)

LIBRARY_APP = replace(
    LIBRARY, scripted_model="tests.sample_app:scripted_models", offline_records="tests.sample_app:offline_records"
)
