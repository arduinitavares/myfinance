"""Module for backend tests test_europe_transfer_cleanup_migration."""

from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Never, cast

import app.database_manager as database_manager_module
import app.migrations.migrate_europe_iban_reclassification as migration_module
import app.migrations.run_migrations as run_migrations_module
import pytest
from app import config
from app.migrations.migrate_europe_iban_reclassification import (
    _contains_known_iban,
    _load_account_roles,
    migrate_europe_iban_reclassification,
)
from app.migrations.run_migrations import MIGRATIONS, run_migrations
from app.models.classification import (
    ClassificationSession,
    ClassificationSessionStatus,
    RecurrencePattern,
)
from app.models.imports import ImportSession
from app.models.statistics import FinancialStatistics, StatisticsPeriod
from app.models.transaction import (
    ExpenseCategory,
    Transaction,
    TransactionType,
    TransferCategory,
)
from sqlalchemy import text
from sqlalchemy.orm import Session

EXPECTED_RECOMPUTED_EXPENSES: float = 150.0
EXPECTED_RECOMPUTED_EXPENSE_COUNT: int = 2


@pytest.fixture(autouse=True)
def account_roles_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "settings", replace(config.settings, data_dir=tmp_path))
    example = Path(__file__).resolve().parents[1] / "europe-account-roles.example.json"
    destination = tmp_path / "europe-account-roles.local.json"
    destination.write_bytes(example.read_bytes())
    return destination


@dataclass(frozen=True)
class MigrationFixture:
    """Transaction identifiers used by the migration scenario."""

    belfius_settlement_id: int
    recurrence_pattern_id: int
    europe_loan_payment_id: int
    compact_beobank_settlement_id: int
    internal_transfer_id: int
    mastercard_payment_id: int
    wise_row_id: int
    parser_artifact_id: int


def _create_import_session(
    db_session: Session,
    *,
    extractor_id: str | None = None,
    suffix: str,
) -> ImportSession:
    session = ImportSession(
        file_name=f"statement-{suffix}.pdf",
        file_hash=f"hash-{suffix}",
        mime_type="application/pdf",
        status="committed",
        extractor_id=extractor_id,
    )
    db_session.add(session)
    db_session.flush()
    return session


def _create_transaction(
    db_session: Session,
    **fields: object,
) -> Transaction:
    account_number = cast("str", fields.pop("account_number"))
    description = cast("str", fields.pop("description"))
    amount = cast("float", fields.pop("amount"))
    transaction_type = cast("TransactionType", fields.pop("transaction_type"))
    expense_category = cast(
        "ExpenseCategory | None",
        fields.pop("expense_category", None),
    )
    transfer_category = cast(
        "TransferCategory | None",
        fields.pop("transfer_category", None),
    )
    counterparty_account = cast("str | None", fields.pop("counterparty_account", None))
    import_source_description = cast(
        "str | None",
        fields.pop("import_source_description", None),
    )
    import_session_id = cast("int | None", fields.pop("import_session_id", None))
    source_bank = cast("str", fields.pop("source_bank", "Beobank"))
    assert fields == {}
    transaction = Transaction(
        account_number=account_number,
        transaction_date=date(2025, 1, 15),
        amount=amount,
        currency="EUR",
        description=description,
        counterparty_name="Counterparty",
        counterparty_account=counterparty_account,
        import_source_description=import_source_description,
        import_session_id=import_session_id,
        transaction_type=transaction_type,
        expense_category=expense_category,
        transfer_category=transfer_category,
        source_bank=source_bank,
    )
    db_session.add(transaction)
    db_session.flush()
    return transaction


def _attach_active_legacy_recurrence(
    db_session: Session,
    *,
    transaction: Transaction,
    category: str,
) -> RecurrencePattern:
    session = ClassificationSession(
        transaction_id=transaction.id,
        status=ClassificationSessionStatus.ACCEPTED,
        provider_name="manual",
        model_name="manual",
        final_transaction_type=TransactionType.EXPENSE,
        final_category=category,
    )
    db_session.add(session)
    db_session.flush()

    pattern = RecurrencePattern(
        source_session_id=session.id,
        seed_transaction_id=transaction.id,
        normalized_description_key=transaction.description.lower(),
        source_bank=transaction.source_bank,
        currency=transaction.currency,
        transaction_type=TransactionType.EXPENSE,
        category=category,
        frequency="monthly",
        active=True,
    )
    db_session.add(pattern)
    db_session.flush()

    transaction.recurrence_pattern_id = pattern.id
    db_session.flush()
    return pattern


def _require_id(value: int | None) -> int:
    assert value is not None
    return value


def _seed_reclassification_fixture(db_session: Session) -> MigrationFixture:
    mastercard_session = _create_import_session(
        db_session,
        extractor_id="beobank_mastercard_pdf_v1",
        suffix="mastercard",
    )
    parser_session = _create_import_session(
        db_session,
        extractor_id="beobank_mastercard_pdf_v1",
        suffix="parser-artifact",
    )
    belfius_settlement = _create_transaction(
        db_session,
        account_number="BE00002000000002",
        description="Monthly reimbursement to Belfius card",
        amount=-240.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account="BE00003000000003",
        source_bank="Belfius",
    )
    recurrence_pattern = _attach_active_legacy_recurrence(
        db_session,
        transaction=belfius_settlement,
        category=ExpenseCategory.CREDIT_PAYMENT.value,
    )
    europe_loan_payment = _create_transaction(
        db_session,
        account_number="00000000001",
        description="Europe payment to loan account",
        amount=-175.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.DEBT,
        counterparty_account="BE00004000000004",
        source_bank="Beobank",
    )
    compact_beobank_settlement = _create_transaction(
        db_session,
        account_number="00000000001",
        description="Compact cash account reimbursement BE00003000000003",
        amount=-320.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        source_bank="Beobank",
    )
    internal_transfer = _create_transaction(
        db_session,
        account_number="BE00001000000001",
        description="Transfer between Europe cash accounts",
        amount=-90.0,
        transaction_type=TransactionType.TRANSFER,
        transfer_category=TransferCategory.INTERNAL_TRANSFER,
        counterparty_account="BE00002000000002",
        source_bank="Beobank",
    )
    mastercard_payment = _create_transaction(
        db_session,
        account_number="****1234",
        description="BETALING CARD PAYMENT IBAN BE00001000000001",
        amount=240.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        import_session_id=mastercard_session.id,
        source_bank="Beobank",
    )
    wise_row = _create_transaction(
        db_session,
        account_number="BE00002000000002",
        description="Wise transfer to shared wallet",
        amount=-65.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account="BE00003000000003",
        source_bank="Belfius",
    )
    parser_artifact = _create_transaction(
        db_session,
        account_number="****5678",
        description="BETALING -2 IBAN BE00001000000001",
        amount=85.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        import_session_id=parser_session.id,
        source_bank="Beobank",
    )
    return MigrationFixture(
        belfius_settlement_id=_require_id(belfius_settlement.id),
        recurrence_pattern_id=_require_id(recurrence_pattern.id),
        europe_loan_payment_id=_require_id(europe_loan_payment.id),
        compact_beobank_settlement_id=_require_id(compact_beobank_settlement.id),
        internal_transfer_id=_require_id(internal_transfer.id),
        mastercard_payment_id=_require_id(mastercard_payment.id),
        wise_row_id=_require_id(wise_row.id),
        parser_artifact_id=_require_id(parser_artifact.id),
    )


def _seed_financial_statistics(db_session: Session) -> None:
    for period, stats_date in (
        (StatisticsPeriod.MONTHLY, date(2025, 1, 31)),
        (StatisticsPeriod.ALL_TIME, None),
    ):
        db_session.add(
            FinancialStatistics(
                period=period,
                date=stats_date,
                period_income=0.0,
                period_expenses=565.0,
                period_net_savings=-565.0,
                savings_rate=0.0,
                total_income=0.0,
                total_expenses=565.0,
                total_net_savings=-565.0,
                income_count=0,
                expense_count=4,
                average_income=0.0,
                average_expense=141.25,
                yearly_income=0.0,
                yearly_expenses=565.0,
            )
        )


def _assert_reclassification_results(
    db_session: Session,
    fixture: MigrationFixture,
) -> None:
    refreshed_settlement = db_session.get(Transaction, fixture.belfius_settlement_id)
    assert refreshed_settlement is not None
    assert refreshed_settlement.transaction_type == TransactionType.TRANSFER
    assert (
        refreshed_settlement.transfer_category
        == TransferCategory.CREDIT_CARD_SETTLEMENT
    )
    assert refreshed_settlement.expense_category is None
    assert refreshed_settlement.income_category is None
    assert refreshed_settlement.recurrence_pattern_id is None

    refreshed_pattern = db_session.get(RecurrencePattern, fixture.recurrence_pattern_id)
    assert refreshed_pattern is not None
    assert refreshed_pattern.active is False

    refreshed_loan_payment = db_session.get(Transaction, fixture.europe_loan_payment_id)
    assert refreshed_loan_payment is not None
    assert refreshed_loan_payment.transaction_type == TransactionType.TRANSFER
    assert (
        refreshed_loan_payment.transfer_category == TransferCategory.DEBT_REPAYMENT_SENT
    )

    refreshed_internal_transfer = db_session.get(
        Transaction, fixture.internal_transfer_id
    )
    assert refreshed_internal_transfer is not None
    assert refreshed_internal_transfer.transaction_type == TransactionType.TRANSFER
    assert (
        refreshed_internal_transfer.transfer_category
        == TransferCategory.INTERNAL_TRANSFER
    )

    refreshed_compact_settlement = db_session.get(
        Transaction, fixture.compact_beobank_settlement_id
    )
    assert refreshed_compact_settlement is not None
    assert refreshed_compact_settlement.transaction_type == TransactionType.TRANSFER
    assert (
        refreshed_compact_settlement.transfer_category
        == TransferCategory.CREDIT_CARD_SETTLEMENT
    )

    refreshed_mastercard_payment = db_session.get(
        Transaction, fixture.mastercard_payment_id
    )
    assert refreshed_mastercard_payment is not None
    assert refreshed_mastercard_payment.transaction_type == TransactionType.TRANSFER
    assert (
        refreshed_mastercard_payment.transfer_category
        == TransferCategory.CREDIT_CARD_SETTLEMENT
    )

    refreshed_wise = db_session.get(Transaction, fixture.wise_row_id)
    assert refreshed_wise is not None
    assert refreshed_wise.transaction_type == TransactionType.EXPENSE
    assert refreshed_wise.transfer_category is None

    refreshed_parser_artifact = db_session.get(Transaction, fixture.parser_artifact_id)
    assert refreshed_parser_artifact is not None
    assert refreshed_parser_artifact.description.endswith("-2 IBAN BE00001000000001")
    assert refreshed_parser_artifact.transaction_type == TransactionType.EXPENSE
    assert refreshed_parser_artifact.transfer_category is None


def _assert_pattern_links_removed(
    db_session: Session,
    fixture: MigrationFixture,
) -> None:
    active_pattern_links = (
        db_session.query(Transaction)
        .join(
            RecurrencePattern, Transaction.recurrence_pattern_id == RecurrencePattern.id
        )
        .filter(
            Transaction.id.in_(
                [
                    fixture.belfius_settlement_id,
                    fixture.europe_loan_payment_id,
                    fixture.mastercard_payment_id,
                ]
            ),
            RecurrencePattern.active.is_(True),
        )
        .count()
    )
    assert active_pattern_links == 0


def _assert_recomputed_statistics(db_session: Session) -> None:
    monthly_stats = (
        db_session.query(FinancialStatistics)
        .filter(
            FinancialStatistics.period == StatisticsPeriod.MONTHLY,
            FinancialStatistics.date == date(2025, 1, 31),
        )
        .one()
    )
    all_time_stats = (
        db_session.query(FinancialStatistics)
        .filter(FinancialStatistics.period == StatisticsPeriod.ALL_TIME)
        .one()
    )
    assert monthly_stats.period_expenses == EXPECTED_RECOMPUTED_EXPENSES
    assert monthly_stats.total_expenses == EXPECTED_RECOMPUTED_EXPENSES
    assert monthly_stats.expense_count == EXPECTED_RECOMPUTED_EXPENSE_COUNT
    assert all_time_stats.period_expenses == EXPECTED_RECOMPUTED_EXPENSES
    assert all_time_stats.total_expenses == EXPECTED_RECOMPUTED_EXPENSES


def test_contains_known_iban_returns_single_match_only() -> None:
    roles = _load_account_roles()
    """Verify contains known iban returns single match only."""
    assert _contains_known_iban(roles, "IBAN BE00003000000003") == "BE00003000000003"
    assert (
        _contains_known_iban(roles, "IBAN BE00003000000003 and BE00004000000004")
        is None
    )
    assert _contains_known_iban(roles, "nothing to see here") is None


def test_migrate_europe_iban_reclassification_rewrites_only_deterministic_rows(
    db_session: Session,
) -> None:
    """Verify migration rewrites only deterministic rows."""
    fixture = _seed_reclassification_fixture(db_session)
    _seed_financial_statistics(db_session)
    db_session.commit()

    summary = migrate_europe_iban_reclassification(db_session)
    db_session.expire_all()

    _assert_reclassification_results(db_session, fixture)
    _assert_pattern_links_removed(db_session, fixture)
    _assert_recomputed_statistics(db_session)
    assert summary == {
        "updated_transactions": 4,
        "skipped_wise": 1,
        "skipped_no_signal": 0,
        "skipped_ambiguous": 0,
        "skipped_parser_artifact": 1,
        "deactivated_patterns": 1,
        "detached_transactions": 1,
        "recomputed_aggregates": 1,
    }


def test_run_migrations_reclassifies_settlement_imported_after_baseline(
    db_session: Session,
) -> None:
    roles = _load_account_roles()
    """Verify recurring startup cleanup handles a post-baseline settlement."""
    run_migrations()
    recorded_names = set(
        db_session.execute(text("SELECT name FROM schema_migrations")).scalars()
    )
    assert MIGRATIONS[0].name in recorded_names

    local_identifier = next(
        identifier
        for identifier, role in roles.local_identifiers.items()
        if role == "cash_account"
    )
    reimbursement_identifier = next(
        identifier
        for identifier, role in roles.ibans.items()
        if role == "credit_reimbursement_account"
    )
    settlement = _create_transaction(
        db_session,
        account_number=local_identifier,
        description="Synthetic post-baseline card settlement",
        amount=-1.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account=reimbursement_identifier,
        source_bank="Beobank",
    )
    settlement_id = _require_id(settlement.id)
    db_session.commit()

    result = run_migrations()
    db_session.expire_all()

    refreshed = db_session.get(Transaction, settlement_id)
    assert result.applied_names == ()
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.TRANSFER
    assert refreshed.transfer_category == TransferCategory.CREDIT_CARD_SETTLEMENT
    assert refreshed.expense_category is None


def test_run_migrations_calls_europe_cleanup_once_per_startup(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the baseline and recurring pass do not duplicate Europe cleanup."""
    db_session.execute(text("DROP TABLE IF EXISTS schema_migrations"))
    db_session.commit()
    cleanup_calls: list[str] = []

    def count_real_cleanup(db: Session) -> dict[str, int]:
        cleanup_calls.append("called")
        return migrate_europe_iban_reclassification(db)

    monkeypatch.setattr(
        database_manager_module,
        "migrate_europe_iban_reclassification",
        count_real_cleanup,
    )
    monkeypatch.setattr(
        run_migrations_module,
        "migrate_europe_iban_reclassification",
        count_real_cleanup,
    )

    run_migrations()
    assert cleanup_calls == ["called"]

    run_migrations()
    assert cleanup_calls == ["called", "called"]


def test_migrate_europe_iban_reclassification_skips_recompute_when_nothing_changes(
    db_session: Session,
) -> None:
    """Verify migration skips recompute when nothing changes."""
    already_correct = _create_transaction(
        db_session,
        account_number="BE00001000000001",
        description="Savings shuffle",
        amount=-120.0,
        transaction_type=TransactionType.TRANSFER,
        transfer_category=TransferCategory.INTERNAL_TRANSFER,
        counterparty_account="BE00002000000002",
        source_bank="Beobank",
    )
    db_session.commit()

    summary = migrate_europe_iban_reclassification(db_session)
    db_session.expire_all()

    refreshed = db_session.get(Transaction, already_correct.id)
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.TRANSFER
    assert refreshed.transfer_category == TransferCategory.INTERNAL_TRANSFER
    assert db_session.query(FinancialStatistics).count() == 0
    assert summary == {
        "updated_transactions": 0,
        "skipped_wise": 0,
        "skipped_no_signal": 0,
        "skipped_ambiguous": 0,
        "skipped_parser_artifact": 0,
        "deactivated_patterns": 0,
        "detached_transactions": 0,
        "recomputed_aggregates": 0,
    }


def test_migrate_europe_iban_reclassification_skips_conflicting_known_account_signals(
    db_session: Session,
) -> None:
    """Verify migration skips conflicting known account signals."""
    conflicting = _create_transaction(
        db_session,
        account_number="BE00001000000001",
        description="Statement note mentions IBAN BE00004000000004",
        amount=-210.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account="BE00003000000003",
        import_source_description="Imported text also mentions IBAN BE00003000000003",
        source_bank="Beobank",
    )
    db_session.commit()

    summary = migrate_europe_iban_reclassification(db_session)
    db_session.expire_all()

    refreshed = db_session.get(Transaction, conflicting.id)
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.EXPENSE
    assert refreshed.transfer_category is None
    assert refreshed.expense_category == ExpenseCategory.CREDIT_PAYMENT
    assert db_session.query(FinancialStatistics).count() == 0
    assert summary == {
        "updated_transactions": 0,
        "skipped_wise": 0,
        "skipped_no_signal": 0,
        "skipped_ambiguous": 1,
        "skipped_parser_artifact": 0,
        "deactivated_patterns": 0,
        "detached_transactions": 0,
        "recomputed_aggregates": 0,
    }


def test_migration_skips_non_europe_row_with_known_iban_pair(
    db_session: Session,
) -> None:
    """Verify migration skips non Europe rows with known IBANs."""
    non_europe = _create_transaction(
        db_session,
        account_number="BE00002000000002",
        description="ING note for IBAN pair already known",
        amount=-240.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account="BE00003000000003",
        source_bank="ing",
    )
    db_session.commit()

    summary = migrate_europe_iban_reclassification(db_session)
    db_session.expire_all()

    refreshed = db_session.get(Transaction, non_europe.id)
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.EXPENSE
    assert refreshed.transfer_category is None
    assert refreshed.expense_category == ExpenseCategory.CREDIT_PAYMENT
    assert db_session.query(FinancialStatistics).count() == 0
    assert summary == {
        "updated_transactions": 0,
        "skipped_wise": 0,
        "skipped_no_signal": 0,
        "skipped_ambiguous": 0,
        "skipped_parser_artifact": 0,
        "deactivated_patterns": 0,
        "detached_transactions": 0,
        "recomputed_aggregates": 0,
    }


def test_migrate_europe_iban_reclassification_counts_missing_pair_as_no_signal(
    db_session: Session,
) -> None:
    """Verify migrate europe iban reclassification counts missing pair as no signal."""
    no_pair = _create_transaction(
        db_session,
        account_number="00000000001",
        description="Cash account row without owned counterparty evidence",
        amount=-240.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        source_bank="Beobank",
    )
    db_session.commit()

    summary = migrate_europe_iban_reclassification(db_session)
    db_session.expire_all()

    refreshed = db_session.get(Transaction, no_pair.id)
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.EXPENSE
    assert refreshed.transfer_category is None
    assert refreshed.expense_category == ExpenseCategory.CREDIT_PAYMENT
    assert summary == {
        "updated_transactions": 0,
        "skipped_wise": 0,
        "skipped_no_signal": 1,
        "skipped_ambiguous": 0,
        "skipped_parser_artifact": 0,
        "deactivated_patterns": 0,
        "detached_transactions": 0,
        "recomputed_aggregates": 0,
    }


def test_migrate_europe_iban_reclassification_rolls_back_when_recompute_fails(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify migrate europe iban reclassification rolls back when recompute fails."""
    settlement = _create_transaction(
        db_session,
        account_number="BE00002000000002",
        description="Monthly reimbursement to Belfius card",
        amount=-240.0,
        transaction_type=TransactionType.EXPENSE,
        expense_category=ExpenseCategory.CREDIT_PAYMENT,
        counterparty_account="BE00003000000003",
        source_bank="Belfius",
    )
    db_session.commit()

    def fail_initialize_statistics(*_args: object, **_kwargs: object) -> Never:
        msg = "forced recompute failure"
        raise RuntimeError(msg)

    monkeypatch.setattr(
        migration_module.StatisticsService,
        "initialize_statistics",
        fail_initialize_statistics,
    )

    with pytest.raises(RuntimeError, match="forced recompute failure"):
        migrate_europe_iban_reclassification(db_session)

    db_session.expire_all()
    refreshed = db_session.get(Transaction, settlement.id)
    assert refreshed is not None
    assert refreshed.transaction_type == TransactionType.EXPENSE
    assert refreshed.transfer_category is None
    assert refreshed.expense_category == ExpenseCategory.CREDIT_PAYMENT
    assert db_session.query(FinancialStatistics).count() == 0


def test_invalid_account_roles_are_rejected_before_migration(
    db_session: Session, account_roles_config: Path
) -> None:
    account_roles_config.write_text(
        '{"ibans": {"invalid-identifier": "cash_account"}}', encoding="utf-8"
    )

    with pytest.raises(
        ValueError, match="Invalid Europe account roles configuration"
    ) as error:
        migrate_europe_iban_reclassification(db_session)

    assert "invalid-identifier" not in str(error.value)


def test_missing_account_roles_leave_identifier_matching_disabled(
    account_roles_config: Path,
) -> None:
    account_roles_config.unlink()

    roles = _load_account_roles()

    assert roles.ibans == {}
    assert roles.local_identifiers == {}
