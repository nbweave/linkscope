"""Column geometry for the variable-width offer sheet."""

from __future__ import annotations

from dataclasses import dataclass

from openpyxl.utils import get_column_letter

from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.reporting.errors import ReportError

OFFER_RD_ROW = 4
OFFER_GROWTH_ROW = 11


@dataclass(frozen=True)
class OfferLayout:
    """Resolved offer-sheet columns for one supported competitor count."""

    n: int
    label_col: int
    client_col: int
    first_competitor_col: int
    last_competitor_col: int
    average_col: int
    gap_col: int
    tariff_start_col: int
    client_script_compatible: bool

    @property
    def competitor_cols(self) -> range:
        return range(self.first_competitor_col, self.last_competitor_col + 1)

    @property
    def domain_cols(self) -> range:
        return range(self.client_col, self.last_competitor_col + 1)

    @property
    def tariff_qty_col(self) -> int:
        return self.tariff_start_col + 1

    @property
    def tariff_price_col(self) -> int:
        return self.tariff_start_col + 2

    def col_letter(self, index: int) -> str:
        return get_column_letter(index)

    def average_formula(self, row: int) -> str:
        first = self.col_letter(self.first_competitor_col)
        last = self.col_letter(self.last_competitor_col)
        return f"=AVERAGE({first}{row}:{last}{row})"

    def dynamics_formula(self, col: int) -> str:
        letter = self.col_letter(col)
        return f"={letter}{OFFER_GROWTH_ROW}/{letter}{OFFER_RD_ROW}"


def offer_layout(n: int) -> OfferLayout:
    """Resolve the column map; N=3 preserves the frozen H:J template."""
    n = int(n)
    if n < MIN_COMPETITORS or n > MAX_COMPETITORS:
        raise ReportError(
            f"N={n} вне диапазона {MIN_COMPETITORS}..{MAX_COMPETITORS}"
        )
    return OfferLayout(
        n=n,
        label_col=1,
        client_col=2,
        first_competitor_col=3,
        last_competitor_col=2 + n,
        average_col=3 + n,
        gap_col=3 + n + 1,
        tariff_start_col=3 + n + 2,
        client_script_compatible=n == MIN_COMPETITORS,
    )
