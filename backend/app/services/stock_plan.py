"""Pure stock previews for a verified product and batch. No database writes."""

from dataclasses import dataclass, replace
from datetime import date


_MAX_UNITS = 2_147_483_647


class BatchUnavailable(ValueError):
    """This batch cannot fulfill an otherwise valid request."""


def _count(value):
    if type(value) is not int or not 0 <= value <= _MAX_UNITS:
        raise ValueError("Expected a non-negative integer within stock limits")


@dataclass(frozen=True)
class BatchStock:
    product_id: str
    group_code: str
    pack_amount: int
    retail_amount: int | None
    total_units: int
    sealed_packs: int
    expiry_date: date | None

    def __post_init__(self):
        if self.expiry_date is not None and type(self.expiry_date) is not date:
            raise ValueError("Expected an expiry date without a time")
        if not all(isinstance(k, str) and k.strip() for k in (self.product_id, self.group_code)):
            raise ValueError("Missing product or batch identity")
        for value in (self.total_units, self.sealed_packs, self.pack_amount):
            _count(value)
        if self.pack_amount == 0 or self.loose_units < 0:
            raise ValueError("Invalid pack size or sealed count")
        if self.retail_amount is not None:
            _count(self.retail_amount)
            if not self.retail_amount or self.pack_amount % self.retail_amount:
                raise ValueError("Retail portion must divide the pack exactly")

    @property
    def loose_units(self):
        return self.total_units - self.sealed_packs * self.pack_amount

    def receive(self, packs):
        _count(packs)
        if not packs:
            raise ValueError("Missing inbound packs")
        return replace(self, total_units=self.total_units + packs * self.pack_amount,
                       sealed_packs=self.sealed_packs + packs)


@dataclass(frozen=True)
class IssuePlan:
    before: BatchStock
    after: BatchStock
    whole_packs: int
    portions: int
    opened_packs: int

    @property
    def issued_units(self):
        return self.before.total_units - self.after.total_units

    def reverse(self, current: BatchStock, *, confirmed_sealed_packs: int):
        """Preview a full reversal. Only count packs physically confirmed sealed."""
        _count(confirmed_sealed_packs)
        if confirmed_sealed_packs > self.whole_packs + self.opened_packs:
            raise ValueError("Sealed returns exceed the original allocation")
        if (current.product_id, current.group_code, current.pack_amount) != (
            self.before.product_id, self.before.group_code, self.before.pack_amount
        ):
            raise ValueError("Reversal requires the original product, batch and pack size")
        return replace(current, total_units=current.total_units + self.issued_units,
                       sealed_packs=current.sealed_packs + confirmed_sealed_packs)


def _validate_request(whole_packs, portions, today):
    _count(whole_packs)
    _count(portions)
    if not (whole_packs or portions):
        raise ValueError("Empty issue")
    if type(today) is not date:
        raise ValueError("Expected a business date")


def plan_issue(stock: BatchStock, *, whole_packs: int, portions: int, today: date):
    """Plan one batch after summing all order lines by physical unit."""
    _validate_request(whole_packs, portions, today)
    if stock.expiry_date is None or stock.expiry_date < today:
        raise BatchUnavailable("Batch expiry unknown or expired")
    if portions and stock.retail_amount is None:
        raise BatchUnavailable("Retail disabled")
    loose_demand = portions * (stock.retail_amount or 0)
    shortage = max(0, loose_demand - stock.loose_units)
    opened = (shortage + stock.pack_amount - 1) // stock.pack_amount
    if whole_packs + opened > stock.sealed_packs:
        raise BatchUnavailable("Insufficient stock or sealed packs")
    after = replace(stock,
                    total_units=stock.total_units - whole_packs * stock.pack_amount - loose_demand,
                    sealed_packs=stock.sealed_packs - whole_packs - opened)
    return IssuePlan(stock, after, whole_packs, portions, opened)


def suggest_batches(batches, *, product_id: str, pack_amount: int, retail_amount: int | None,
                    whole_packs: int, portions: int, today: date):
    """Rank single-batch alternatives only. Never mix lots or change the selected SKU."""
    _validate_request(whole_packs, portions, today)
    plans = []
    for batch in batches:
        if (batch.product_id, batch.pack_amount, batch.retail_amount) != (
            product_id, pack_amount, retail_amount
        ):
            continue
        try:
            plan = plan_issue(batch, whole_packs=whole_packs, portions=portions, today=today)
        except BatchUnavailable:
            continue
        plans.append(plan)
    return sorted(plans, key=lambda p: (p.before.expiry_date, p.opened_packs, p.before.group_code))
