"""Additive offer migration; the caller owns the transaction."""
from sqlalchemy import inspect

from goodprice.models import (
    AnalysisCache,
    ListingOffer,
    ManualQuote,
    MediaAsset,
    NotificationDelivery,
    NotificationEvent,
    OfferEvaluationRecord,
    OfferObservation,
    SchemaVersion,
    TaskRun,
    WorkItem,
    XianyuVerification,
)


def migrate_offer_schema(session) -> None:
    connection = session.connection()
    tables = set(inspect(connection).get_table_names())
    legacy = "schema_versions" not in tables and "watch_tasks" in tables
    for model in (SchemaVersion, ListingOffer, OfferObservation, ManualQuote, OfferEvaluationRecord, MediaAsset, AnalysisCache,
                  TaskRun, WorkItem, NotificationEvent, NotificationDelivery, XianyuVerification):
        model.__table__.create(connection, checkfirst=True)
    if session.get(SchemaVersion, 1) is None:
        session.add(SchemaVersion(id=1, version=3, legacy_install=legacy))
    else:
        marker = session.get(SchemaVersion, 1)
        marker.version = max(marker.version, 3)
