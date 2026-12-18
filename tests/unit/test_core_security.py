"""Offline unit tests for CoreSettings, MultiFernet rotation, and UserContext."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from datapilot.core.errors import FailClosedError, FailureDisposition
from datapilot.core.security import (
    CoreSettings,
    CredentialCipher,
    RowFilter,
    TableGrant,
    UserContext,
)


def _gen_key() -> str:
    return Fernet.generate_key().decode("ascii")


def test_core_settings_validates_keys_and_masks_secret_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CoreSettings loads valid keys, ignores unrelated env vars, and masks secrets."""
    key_new, key_old = _gen_key(), _gen_key()
    monkeypatch.setenv("DATAPILOT_APP_ENV", "prod")
    monkeypatch.setenv("DATAPILOT_SECRET_KEYS", f"{key_new},{key_old}")
    monkeypatch.setenv("DATAPILOT_UNRELATED_FUTURE_VAR", "ignored")

    settings = CoreSettings()  # type: ignore[call-arg]
    assert settings.app_env == "prod"
    assert key_new not in str(settings)
    assert key_new not in repr(settings)
    assert key_old not in str(settings.model_dump())

    cipher = settings.build_cipher()
    assert repr(cipher) == "CredentialCipher(keys=2)"
    assert key_new not in repr(cipher)
    assert key_old not in str(cipher)


def test_core_settings_fails_fast_on_missing_or_invalid_master_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or malformed DATAPILOT_SECRET_KEYS fails immediately on startup."""
    monkeypatch.delenv("DATAPILOT_SECRET_KEYS", raising=False)
    with pytest.raises(ValidationError):
        CoreSettings()  # type: ignore[call-arg]

    monkeypatch.setenv("DATAPILOT_SECRET_KEYS", "not-a-valid-fernet-key")
    with pytest.raises(ValidationError, match="Invalid Fernet secret key"):
        CoreSettings()  # type: ignore[call-arg]


def test_credential_cipher_supports_seamless_key_rotation_and_rejects_tampering() -> None:
    """New keys encrypt fresh secrets while historical keys remain decryptable."""
    old_key = _gen_key()
    new_key = _gen_key()
    unrelated_key = _gen_key()

    old_cipher = CredentialCipher([old_key])
    legacy_token = old_cipher.encrypt("doris_ro_pass_#2026")

    rotated_cipher = CredentialCipher.from_secret_keys(f"{new_key}, {old_key}")
    fresh_token = rotated_cipher.encrypt("mysql_ro_pass_#2026")

    assert rotated_cipher.decrypt(legacy_token) == "doris_ro_pass_#2026"
    assert rotated_cipher.decrypt(fresh_token) == "mysql_ro_pass_#2026"
    assert CredentialCipher([new_key]).decrypt(fresh_token) == "mysql_ro_pass_#2026"
    with pytest.raises(FailClosedError):
        old_cipher.decrypt(fresh_token)

    tampered = fresh_token[:-4] + ("AAAA" if not fresh_token.endswith("AAAA") else "BBBB")
    foreign_token = CredentialCipher([unrelated_key]).encrypt("secret")
    for bad_token in (tampered, foreign_token, "corrupted-token", "非ASCII密文"):
        with pytest.raises(FailClosedError) as exc_info:
            rotated_cipher.decrypt(bad_token)
        assert exc_info.value.disposition is FailureDisposition.FAIL_CLOSED
        assert exc_info.value.code == "CREDENTIAL_DECRYPT_FAILED"
        assert new_key not in str(exc_info.value)
        assert old_key not in str(exc_info.value)


def test_credential_cipher_rejects_empty_or_invalid_keys() -> None:
    """Constructing CredentialCipher with empty or malformed keys fails closed."""
    with pytest.raises(FailClosedError) as empty_exc:
        CredentialCipher([])
    assert empty_exc.value.code == "INVALID_SECRET_KEY"

    with pytest.raises(FailClosedError) as bad_exc:
        CredentialCipher(["bad-key"])
    assert bad_exc.value.code == "INVALID_SECRET_KEY"


def test_table_grant_and_user_context_enforce_explicit_whitelist_and_fail_closed() -> None:
    """Unauthorized tables fail closed; wildcards and raw SQL filter syntax are blocked."""
    ctx = UserContext(
        user_id="u_1001",
        dept_id="growth_ads",
        roles=frozenset({"ads_operator"}),
        table_grants={
            "Doris_DW.DWS_Google_Ads_Daily": TableGrant(
                allowed_columns=frozenset({"dt", "country", "spend_usd"}),
                pii_columns=frozenset({"user_phone"}),
                row_filters=(RowFilter(column="country", op="eq", values=("US",)),),
            )
        },
    )
    grant = ctx.require_table_grant("doris_dw.dws_google_ads_daily")
    assert grant.allowed_columns == frozenset({"dt", "country", "spend_usd"})
    assert ctx.get_table_grant("doris_dw.dwd_subscriptions") is None
    with pytest.raises(FailClosedError) as exc_info:
        ctx.require_table_grant("doris_dw.dwd_subscriptions")
    assert exc_info.value.code == "TABLE_ACCESS_DENIED"

    with pytest.raises(ValidationError):
        TableGrant(allowed_columns=frozenset())
    with pytest.raises(ValidationError):
        TableGrant(allowed_columns=frozenset({"*"}))
    with pytest.raises(ValidationError):
        TableGrant(allowed_columns=frozenset({"dt"}), pii_columns=frozenset({"*"}))
    with pytest.raises(ValidationError):
        RowFilter(column="country = 'US' OR 1=1", op="eq", values=("US",))
    with pytest.raises(ValidationError):
        RowFilter(column="country", op="eq", values=("US", "CA"))
    with pytest.raises(ValidationError):
        RowFilter(column="country", op="in", values=())
    with pytest.raises(ValidationError):
        UserContext(user_id="u1", dept_id="d1", table_grants={"*": grant})
    with pytest.raises(ValidationError):
        UserContext(user_id="   ", dept_id="d1")
    with pytest.raises(ValidationError):
        UserContext(user_id="u1", dept_id="d1", table_grants={"db.T1": grant, "db.t1": grant})


def test_rls_policy_hash_is_order_independent_and_change_sensitive() -> None:
    """Identical policies in different declaration orders hash identically; any change differs."""
    ctx_a = UserContext(
        user_id="u_1",
        dept_id="growth",
        table_grants={
            "dw.ads": TableGrant(
                allowed_columns=frozenset({"dt", "country", "spend"}),
                pii_columns=frozenset({"email", "phone"}),
                row_filters=(
                    RowFilter(column="country", op="in", values=("US", "CA", "US")),
                    RowFilter(column="is_test", op="eq", values=(False,)),
                ),
            ),
            "dw.subs": TableGrant(allowed_columns=frozenset({"dt", "mrr"})),
        },
    )
    ctx_b = UserContext(
        user_id="u_2",
        dept_id="growth",
        table_grants={
            "DW.SUBS": TableGrant(allowed_columns=frozenset({"mrr", "dt"})),
            "DW.ADS": TableGrant(
                allowed_columns=frozenset({"spend", "dt", "country"}),
                pii_columns=frozenset({"phone", "email"}),
                row_filters=(
                    RowFilter(column="is_test", op="eq", values=(False,)),
                    RowFilter(column="country", op="in", values=("CA", "US")),
                ),
            ),
        },
    )
    assert ctx_a.rls_policy_hash == ctx_b.rls_policy_hash
    assert len(ctx_a.rls_policy_hash) == 64

    ctx_more_col = UserContext(
        user_id="u_1",
        dept_id="growth",
        table_grants={
            "dw.ads": TableGrant(
                allowed_columns=frozenset({"dt", "country", "spend", "clicks"}),
                pii_columns=frozenset({"email", "phone"}),
                row_filters=ctx_a.table_grants["dw.ads"].row_filters,
            ),
            "dw.subs": ctx_a.table_grants["dw.subs"],
        },
    )
    ctx_more_country = UserContext(
        user_id="u_1",
        dept_id="growth",
        table_grants={
            "dw.ads": TableGrant(
                allowed_columns=frozenset({"dt", "country", "spend"}),
                pii_columns=frozenset({"email", "phone"}),
                row_filters=(
                    RowFilter(column="country", op="in", values=("US", "CA", "GB")),
                    RowFilter(column="is_test", op="eq", values=(False,)),
                ),
            ),
            "dw.subs": ctx_a.table_grants["dw.subs"],
        },
    )
    assert ctx_a.rls_policy_hash != ctx_more_col.rls_policy_hash
    assert ctx_a.rls_policy_hash != ctx_more_country.rls_policy_hash
