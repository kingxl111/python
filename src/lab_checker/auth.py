"""Учебная аутентификация по фиксированным непрозрачным токенам."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from lab_checker.errors import ConfigurationError, SubmissionError
from lab_checker.models import Submission
from lab_checker.parsing import NonEmptyStr, decode_json

Role = Literal["student", "teacher"]


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    role: Role
    assignment_ids: frozenset[str] = frozenset()

    def can_read(self, submission: Submission) -> bool:
        if self.role == "student":
            return submission.student_id == self.subject
        return submission.assignment_id in self.assignment_ids


class TokenInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    token: NonEmptyStr
    role: Role
    subject: NonEmptyStr
    assignment_ids: list[NonEmptyStr] = []


_TOKENS = TypeAdapter(list[TokenInput])


@dataclass(frozen=True, slots=True)
class AuthConfig:
    principals: dict[str, Principal]

    @classmethod
    def from_file(cls, path: Path) -> "AuthConfig":
        try:
            raw = decode_json(path.read_bytes())
            tokens = _TOKENS.validate_python(raw)
        except OSError as exc:
            raise ConfigurationError(f"Файл аутентификации недоступен: {exc}") from exc
        except (SubmissionError, ValidationError) as exc:
            raise ConfigurationError(f"Некорректная конфигурация аутентификации: {exc}") from exc
        principals: dict[str, Principal] = {}
        for item in tokens:
            if item.token in principals:
                raise ConfigurationError("Токен аутентификации описан повторно")
            principals[item.token] = Principal(
                item.subject, item.role, frozenset(item.assignment_ids)
            )
        return cls(principals)

    def authenticate(self, token: str) -> Principal | None:
        return self.principals.get(token)
