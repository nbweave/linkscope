"""Print a quick sample basket for the default USD benchmark market."""

from linkscope.tariffs.assembly import (
    Geo,
    Vertical,
    assemble_basket,
    format_basket,
    west_unit_cost_white,
)

basket = assemble_basket(500, Geo.TIER1, Vertical.STANDARD)
print(format_basket(basket))
print("quantities", basket.quantities)
print("warnings", basket.warnings)
print("unit_cost", west_unit_cost_white())
