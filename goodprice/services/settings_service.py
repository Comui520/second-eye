from contextlib import nullcontext
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from goodprice.config import SECRET_FIELDS, Settings
from goodprice.models import AppSetting, SchemaVersion

# 设置字段只在 goodprice.config.Settings 定义一次。运行时值与数据库覆盖都经同一个
# pydantic 模型校验与类型转换（int/float/bool 由字段类型自动完成），不再维护第二份
# dataclass 字段副本和手写的类型集合，避免两处字段/类型漂移。
RuntimeSettings = Settings


class ProviderCredentialsRequired(ValueError):
    """An edited provider needs credentials for its own address."""


def model_provider_scope(value: str):
    try:
        url = urlsplit(value.strip())
        port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    except ValueError:
        return value.strip().rstrip("/")
    return url.scheme, url.hostname, port, url.path.rstrip("/"), url.query


class SettingsService:
    def __init__(self, session_factory, base: Optional[Settings] = None):
        self._session_factory = session_factory
        self._base = base or Settings(_env_file=None)

    def _overrides(self, session) -> dict[str, str]:
        return {row.key: row.value for row in session.query(AppSetting).all()}

    def _merge(self, overrides: dict[str, str], legacy: bool = False) -> RuntimeSettings:
        values = self._base.model_dump()
        if legacy and "media_total_limit" not in self._base.model_fields_set:
            values["media_total_limit"] = 4
        for key, value in overrides.items():
            if key in values and (value != "" or key in SECRET_FIELDS):
                values[key] = value
        return Settings(_env_file=None, **values)

    def get(self, *, session=None) -> RuntimeSettings:
        with (self._session_factory() if session is None else nullcontext(session)) as reader:
            marker = reader.get(SchemaVersion, 1)
            return self._merge(self._overrides(reader), bool(marker and marker.legacy_install))

    def replace_cookie(self, expected: str, value: str, *, session=None) -> bool:
        """Replace only the expected session, optionally in the caller's transaction."""
        if not value:
            return False
        if session is not None:
            return self._replace_cookie(session, expected, value)
        with self._session_factory() as writer:
            try:
                if not self._replace_cookie(writer, expected, value):
                    return False
                writer.commit()
            except IntegrityError:
                return False
            return True

    def _replace_cookie(self, session, expected, value):
        key = AppSetting.key == "xianyu_cookie"
        previous = session.scalar(select(AppSetting.value).where(key))
        if (self._base.xianyu_cookie if previous is None else previous) != expected:
            return False
        if previous is None:
            session.add(AppSetting(key="xianyu_cookie", value=value))
            session.flush()
            return True
        result = session.execute(update(AppSetting).where(key, AppSetting.value == previous).values(value=value))
        return result.rowcount == 1

    def set_many(self, values: dict[str, str], *, clear_keys=frozenset()) -> RuntimeSettings:
        if set(clear_keys) - SECRET_FIELDS:
            raise ValueError("Only credentials can be explicitly cleared")
        values = {**values, **dict.fromkeys(clear_keys, "")}
        with self._session_factory() as session:
            overrides = self._overrides(session)
            prior_addresses = {
                role: overrides.get(field) or getattr(self._base, field)
                for role in ("llm", "vision") if (field := f"{role}_base_url") in values
            }
            for key, value in values.items():
                if value == "" and key not in clear_keys:
                    overrides.pop(key, None)
                else:
                    overrides[key] = value
            marker = session.get(SchemaVersion, 1)
            validated = self._merge(overrides, bool(marker and marker.legacy_install))
            for role, previous in prior_addresses.items():
                address = getattr(validated, f"{role}_base_url").strip()
                key_field = f"{role}_api_key"
                if (address and getattr(validated, key_field).strip() and not values.get(key_field, "").strip()
                        and model_provider_scope(previous) != model_provider_scope(address)):
                    label = "文本模型" if role == "llm" else "视觉模型"
                    raise ProviderCredentialsRequired(f"{label}服务地址已变更。请填写新地址的 API Key，或先清除已保存的密钥")
            for key, value in values.items():
                row = session.get(AppSetting, key)
                if value == "" and key not in clear_keys:
                    if row:
                        session.delete(row)
                elif row:
                    row.value = value
                else:
                    session.add(AppSetting(key=key, value=value))
            session.commit()
            return validated
