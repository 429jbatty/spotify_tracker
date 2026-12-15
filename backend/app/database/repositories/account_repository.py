from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.database.models import Account, AccountSession, GoogleOAuthState, ProfileOwnershipAssignment, User


class AccountRepository:
    def __init__(self, session: Session):
        self.session = session

    def stage_google_state(self, state_hash: str, created_at: str, visitor_id: str | None = None) -> None:
        self.session.add(GoogleOAuthState(visitor_id=visitor_id, state_hash=state_hash, created_at=created_at))

    def take_google_state(self, state_hash: str) -> tuple[str, str | None] | None:
        """Stage consumption of a state. The caller must hold the write lock."""
        state = self.session.scalars(
            select(GoogleOAuthState).where(GoogleOAuthState.state_hash == state_hash)
        ).first()
        if state is None:
            return None
        self.session.delete(state)
        return state.created_at, state.visitor_id

    def find_by_subject(self, subject: str) -> Account | None:
        return self.session.scalars(select(Account).where(Account.google_subject == subject)).first()

    def find_by_email(self, email: str) -> Account | None:
        return self.session.scalars(select(Account).where(Account.email == email)).first()

    def find_by_id(self, account_id: int) -> Account | None:
        return self.session.get(Account, account_id)

    def create_account(
        self, *, email: str, created_at: str, google_subject: str | None = None,
    ) -> Account:
        account = Account(
            email=email, created_at=created_at, google_subject=google_subject,
        )
        self.session.add(account)
        self.session.flush()
        return account

    def link_google_subject(self, account: Account, subject: str) -> None:
        account.google_subject = subject

    def record_session(self, *, account_id: int, token_hash: str, created_at: str) -> None:
        self.session.add(AccountSession(account_id=account_id, token_hash=token_hash, created_at=created_at))
        self.session.flush()

    def account_for_token(self, token_hash: str) -> tuple[int, str] | None:
        row = self.session.execute(
            select(Account.id, Account.email)
            .join(AccountSession, AccountSession.account_id == Account.id)
            .where(AccountSession.token_hash == token_hash)
        ).one_or_none()
        return (row.id, row.email) if row is not None else None

    def revoke_session(self, token_hash: str) -> None:
        self.session.execute(delete(AccountSession).where(AccountSession.token_hash == token_hash))

    def owned_profile(self, account_id: int) -> User | None:
        return self.session.scalars(select(User).where(User.owner_account_id == account_id)).first()

    def profile_names_for_account(self, account_id: int) -> list[tuple[str, str]]:
        rows = self.session.execute(
            select(User.slug, User.display_name)
            .where(User.owner_account_id == account_id)
            .order_by(User.slug)
        )
        return [tuple(row) for row in rows]

    def assign_profile_owner(
        self, *, user: User, account: Account, assigned_at: str, assigned_by: str,
    ) -> None:
        user.owner_account_id = account.id
        self.session.add(ProfileOwnershipAssignment(
            user_id=user.id, account_id=account.id, assigned_at=assigned_at, assigned_by=assigned_by,
        ))

    def remove_profile_owner(self, user: User) -> None:
        user.owner_account_id = None
