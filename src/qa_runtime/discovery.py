"""Deterministic catalog discovery. Only descriptions and stable IDs participate in ranking."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from typing import Literal, TypedDict, get_args

from qa_runtime.contracts import ExitCode
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import OperationDefinition

type SearchMode = Literal["ranked", "substring"]


class SearchFilters(TypedDict, total=False):
    kinds: Collection[str] | None
    services: Collection[str] | None
    admissions: Collection[str] | None
    mutating: bool | None
    mode: SearchMode


# Keep this vocabulary small and auditable. Aliases apply to whole words
# in both the query and operation metadata, never to executable input.
_GROUPS = (
    ("get", "read", "fetch", "retrieve", "lookup", "получить", "найти", "прочитать", "consultar", "buscar"),
    ("list", "список", "перечень", "listar", "lista"),
    ("create", "add", "создать", "добавить", "crear", "añadir"),
    ("cancel", "void", "отменить", "отмена", "cancelar"),
    ("track", "отследить", "rastrear"),
    ("refund", "reimburse", "возврат", "вернуть", "reembolsar"),
    ("status", "state", "статус", "состояние", "estado"),
    ("order", "orders", "заказ", "заказы", "заказа", "заказов", "pedido", "pedidos"),
    ("shipment", "shipments", "отправление", "отправления", "envío", "envíos"),
    ("payment", "payments", "платеж", "платёж", "платежа", "платежи", "pago", "pagos"),
    ("invoice", "invoices", "счёт", "счет", "счета", "factura", "facturas"),
    ("customer", "customers", "client", "clients", "клиент", "клиенты", "клиента", "cliente", "clientes"),
    ("product", "products", "товар", "товары", "товаров", "producto", "productos"),
    ("item", "items", "элемент", "элементы", "artículo", "artículos"),
    ("inventory", "stock", "остатки", "inventario"),
)
_CANONICAL = {word: group[0] for group in _GROUPS for word in group}
_ARTICLES = {"a", "an", "the", "el", "la", "un", "una", "los", "las"}
_ADMISSIONS = frozenset(get_args(OperationDefinition.model_fields["admission"].annotation))


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _words(value: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", value))


def _concepts(words: set[str]) -> set[str]:
    return {_CANONICAL.get(word, word) for word in words}


def _service(operation: OperationDefinition) -> str | None:
    name = operation.config.get("service") if operation.kind == "http" else None
    # Service keys identify distinct resources in a profile, including by case.
    return name if isinstance(name, str) and name.strip() else None


def _filter(name: str, values: Collection[str] | None, available: Collection[str]) -> set[str]:
    if values is None:
        return set()
    if isinstance(values, (list, tuple, set, frozenset)) and all(isinstance(item, str) for item in values):
        selected = {value.strip() if name == "service" else value.strip().casefold() for value in values}
        if selected.issubset(available):
            return selected
    raise RuntimeFailure(
        ExitCode.INVALID_INPUT,
        f"INVALID_{name.upper()}_FILTER",
        f"Use known, nonempty {name} values",
        source="registry",
        details={"available": sorted(available)[:20]},
    )


def matching(
    operations: tuple[OperationDefinition, ...],
    query: str,
    *,
    kinds: Collection[str] | None = None,
    services: Collection[str] | None = None,
    admissions: Collection[str] | None = None,
    mutating: bool | None = None,
    mode: SearchMode = "ranked",
) -> list[OperationDefinition]:
    """Filter the full catalog, then rank before the caller takes a page."""
    if not isinstance(query, str) or len(query) > 256:
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "DISCOVERY_INPUT_INVALID", "Use a query of up to 256 characters")
    if mode not in ("ranked", "substring"):
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_SEARCH_MODE", "Use ranked or substring search")
    if mutating is not None and not isinstance(mutating, bool):
        raise RuntimeFailure(ExitCode.INVALID_INPUT, "INVALID_MUTATING_FILTER", "Use a boolean mutation filter")
    allowed = _filter("admission", admissions, _ADMISSIONS)
    handlers = _filter("kind", kinds, {item.kind.casefold() for item in operations})
    endpoints = _filter("service", services, {name for item in operations if (name := _service(item))})
    filtered = [
        item
        for item in operations
        if (mutating is None or item.mutating is mutating)
        and (not allowed or item.admission in allowed)
        and (not handlers or item.kind.casefold() in handlers)
        and (not endpoints or _service(item) in endpoints)
    ]
    # OperationRegistry supplies a stable ID order for empty and substring queries.
    if not query.strip():
        return filtered
    if mode == "substring":
        needle = query.strip().casefold()
        return [item for item in filtered if needle in item.id.casefold() or needle in item.purpose.casefold()]

    needle = _normalize(query)
    # A known ID is a precise lookup. Keep literal substring matches, without
    # expanding "orders.get" into unrelated readers of historical orders.
    known_id = any(_normalize(item.id) == needle for item in operations)
    words = _words(needle) - _ARTICLES
    concepts = _concepts(words)
    ranked = []
    for item in filtered:
        identifier, purpose = _normalize(item.id), _normalize(item.purpose)
        id_words = _words(identifier)
        content = id_words | _words(purpose)
        if needle == identifier:
            tier = 0
        elif needle == purpose:
            tier = 1
        elif not known_id and words and words <= content:
            tier = 2
        elif not known_id and concepts and concepts <= _concepts(content):
            tier = 3
        elif needle in identifier or needle in purpose:
            tier = 4
        else:
            continue
        # Prefer a specific ID over an equally matching audit, log or history entry.
        id_concepts = _concepts(id_words)
        key = tier, -len(id_concepts & concepts), len(id_concepts - concepts), item.id
        ranked.append((key, item))
    return [item for _, item in sorted(ranked, key=lambda pair: pair[0])]
