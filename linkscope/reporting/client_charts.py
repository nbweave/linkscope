"""Explicit Excel chart axes, text and non-overlapping presentation regions."""

from __future__ import annotations

from openpyxl.chart.axis import ChartLines
from openpyxl.chart.data_source import AxDataSource, StrData, StrRef, StrVal
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.line import LineProperties
from openpyxl.drawing.text import (
    CharacterProperties, Font, Paragraph, ParagraphProperties, RichTextProperties,
)
from openpyxl.utils.cell import range_to_tuple

def _text(size: int, *, rotation: int = 0) -> RichText:
    properties = CharacterProperties(latin=Font(typeface="Calibri"), sz=size * 100,
                                     solidFill="000000")
    return RichText(bodyPr=RichTextProperties(rot=rotation), p=[Paragraph(
        pPr=ParagraphProperties(defRPr=properties), endParaRPr=properties)])


def _style_title(title, size: int) -> None:
    title.overlay = False
    title.txPr = _text(size)
    for paragraph in title.tx.rich.p:
        paragraph.pPr = ParagraphProperties(defRPr=CharacterProperties(
            latin=Font(typeface="Calibri"), sz=size * 100, solidFill="000000"))
        for run in paragraph.r:
            run.rPr = CharacterProperties(latin=Font(typeface="Calibri"), sz=size * 100,
                                          solidFill="000000", b=size == 18)


def _reference_values(workbook, reference: str):
    sheet, (c1, r1, c2, r2) = range_to_tuple(reference)
    return [workbook[sheet].cell(row, col).value for row in range(r1, r2 + 1)
            for col in range(c1, c2 + 1)]


def _string_reference(workbook, reference: str) -> StrRef:
    values = _reference_values(workbook, reference)
    return StrRef(f=reference, strCache=StrData(ptCount=len(values), pt=[
        StrVal(idx=index, v="" if value is None else str(value))
        for index, value in enumerate(values)]))


def _value_format(chart, workbook, requested: str) -> str:
    values = [abs(value) for series in chart.series
              for value in _reference_values(workbook, series.val.numRef.f)
              if isinstance(value, (int, float))]
    # Fractional forecasts remain quantitative even when every value is below 1.
    if requested == "#,##0" and values and (0 < max(values) < 1 or max(values) >= 1e9):
        return "0.00E+00"
    return requested


def configure_chart(chart, workbook, *, category_title: str, value_title: str,
                    value_format: str, domain_labels: bool = False) -> None:
    """Preserve all series values/references; make their categories and units visible.

    Excel needs string references for domain/DR/month labels, explicit bottom
    category axes, and reserved space outside the plot for title and legend.
    """
    for series in chart.series:
        categories = series.cat.strRef or series.cat.numRef
        series.cat = AxDataSource(strRef=_string_reference(workbook, categories.f))
        if series.tx.strRef is not None:
            series.tx.strRef = _string_reference(workbook, series.tx.strRef.f)
    chart.x_axis.axPos, chart.y_axis.axPos = "b", "l"
    for axis in (chart.x_axis, chart.y_axis):
        axis.delete = False
        axis.tickLblPos = "nextTo"
        axis.crosses = "min"
        axis.majorTickMark = "none"
        axis.minorTickMark = "none"
        axis.spPr = GraphicalProperties(ln=LineProperties(solidFill="C2CAE0", w=9525))
    chart.x_axis.title, chart.y_axis.title = category_title, value_title
    chart.x_axis.txPr = _text(8 if domain_labels else 10,
                              rotation=-2700000 if domain_labels else 0)
    chart.x_axis.tickLblSkip = 1
    chart.y_axis.txPr = _text(10)
    chart.y_axis.numFmt = _value_format(chart, workbook, value_format)
    chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(
        ln=LineProperties(solidFill="B7B7B7", w=6350)))
    chart.x_axis.majorGridlines = None
    _style_title(chart.title, 18)
    _style_title(chart.x_axis.title, 9)
    _style_title(chart.y_axis.title, 9)
    chart.legend.position, chart.legend.overlay = "b", False
    chart.legend.txPr = _text(10)
    chart.legend.spPr = GraphicalProperties(solidFill="FFFFFF",
                                            ln=LineProperties(noFill=True))
    # Native Excel reserves space for tick labels and axis titles. Manual factor
    # rectangles can instead cover the zero line/categories with the legend.
    chart.legend.layout = None
    chart.layout = None
    chart.visible_cells_only = False  # Canonical helper cells stay hidden from client tables.
    chart.graphical_properties = GraphicalProperties(
        solidFill="FFFFFF", ln=LineProperties(solidFill="C2CAE0", w=9525))
