"""Match one bounded batch of committed plays independently of provider polling."""

from backend.app.job_database import job_session_factory
from backend.app.logging_config import configure_logging
from backend.app.observability import operation
from backend.app.services.listening.resolution import resolve_due_events
from backend.app.services.tracking.backlog import report_backlog


def main():
    configure_logging()
    # Deployment owns schema upgrades. A scheduled pass needs no migration lock.
    with job_session_factory(initialize=False) as sessions:
        try:
            with operation("metadata_resolution", trigger="scheduled", scope="multi_profile"):
                with sessions() as session:
                    resolve_due_events(session)
        finally:
            # Include empty and failed passes. A stopped matcher should have no heartbeat.
            report_backlog(sessions)


if __name__ == "__main__":
    main()
