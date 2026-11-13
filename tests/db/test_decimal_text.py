from collections.abc import Iterator
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from stocker.db.base import DecimalText


class _Base(DeclarativeBase):
    """A private registry, so this table never appears in the application's metadata."""


class _Amount(_Base):
    __tablename__ = "amounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[Decimal | None] = mapped_column(DecimalText)


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    _Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _store(session: Session, value: object) -> None:
    session.add(_Amount(id=1, value=value))
    session.commit()
    session.expire_all()


@pytest.mark.parametrize(
    "text_value", ["69.36", "0.00000433", "1234567.123456789012345678", "-30.80", "0"]
)
def test_decimal_roundtrip_is_exact(session: Session, text_value: str) -> None:
    _store(session, Decimal(text_value))

    value = session.scalars(select(_Amount.value)).one()

    assert isinstance(value, Decimal)
    assert value == Decimal(text_value)
    assert str(value) == text_value


def test_stored_form_is_plain_text(session: Session) -> None:
    _store(session, Decimal("1E-7"))

    raw, storage_class = session.execute(text("SELECT value, typeof(value) FROM amounts")).one()

    assert raw == "0.0000001"
    assert storage_class == "text"


def test_none_is_stored_as_null(session: Session) -> None:
    _store(session, None)

    assert session.scalars(select(_Amount.value)).one() is None
    assert session.execute(text("SELECT value IS NULL FROM amounts")).scalar_one() == 1


@pytest.mark.parametrize("bad", [69.36, 69, "69.36", True])
def test_anything_but_decimal_is_refused(session: Session, bad: object) -> None:
    session.add(_Amount(id=1, value=bad))

    with pytest.raises(StatementError) as raised:
        session.commit()

    assert isinstance(raised.value.orig, TypeError)


def test_float_is_refused(session: Session) -> None:
    with pytest.raises(TypeError):
        DecimalText().process_bind_param(69.36, session.get_bind().dialect)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_decimal_is_refused(session: Session, bad: str) -> None:
    with pytest.raises(ValueError):
        DecimalText().process_bind_param(Decimal(bad), session.get_bind().dialect)
