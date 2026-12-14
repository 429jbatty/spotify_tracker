"""Only navigation is client-reported. Derive ownership from the bearer session."""
from fastapi import APIRouter

from backend.app.database.repositories.product_events import record
from backend.app.dependencies import AppSession, OwnedProfile
from backend.app.services.auth.entrypoints import begin_profile_write
from backend.app.schemas import LandingView, SectionView

router = APIRouter(tags=["product"])


@router.post("/product/landing", status_code=204)
def landing(view: LandingView, session: AppSession):
    record(session, "landing_page_viewed", visitor_id=str(view.visitor_id),
           referrer_domain=view.referrer_domain, utm_source=view.utm_source)
    session.commit()


@router.post("/users/{user_slug}/product/view", status_code=204)
def section(view: SectionView, session: AppSession, profile: OwnedProfile):
    begin_profile_write(session, profile)
    record(session, "page_viewed", account_id=profile.actor_account_id,
           user_id=profile.profile_id, section=view.section)
    session.commit()
